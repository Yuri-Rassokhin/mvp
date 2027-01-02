import argparse
import asyncio
from contextlib import asynccontextmanager
import copy
import hashlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import socket
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import Depends, FastAPI, HTTPException, Request, Response, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.security.api_key import APIKeyHeader
import httpx
from rich.console import Console
import uvicorn
import yaml

from .config import (
    ADVERTISE_HOST,
    ADVERTISE_URL,
    API_KEY_HEADER_NAME,
    AUTOROUTER_LIFESPAN_DEV_SLEEP_SEC,
    AUTOROUTER_SCHEMA_PUSH_ATTEMPTS,
    AUTOROUTER_SCHEMA_PUSH_SLEEP_SEC,
    AUTOROUTER_SCHEMA_PUSH_TIMEOUT_SEC,
    AUTOROUTER_UPDATE_DEV_SLEEP_SEC,
    CONSOLE_WIDTH,
    CORS_ORIGINS,
    DEFAULT_COMPONENT_NAME,
    DEFAULT_DEV_BRANCH,
    DEFAULT_PROD_BRANCH,
    DEFAULT_TIER,
    DISABLE_MOCK_TIER,
    FIXED_PORT,
    GATEWAY_BIND_HOST,
    GIT_REMOTE,
    INTEGRATION_NAMESPACE_MODE,
    LOAD_AUTH_REQUIRED,
    MANAGER_OPENAPI_TITLE,
    MESH_PROTOCOL_VERSION,
    METRICS_AUTH_REQUIRED,
    MOCK_DEFAULT_TIMEOUT,
    MODULE_HEADER_NAME,
    OPENAPI_DESCRIPTION,
    OPENAPI_SPEC_VERSION,
    OPENAPI_TITLE,
    OPENAPI_VERSION,
    PORT_RANGE_END,
    PORT_RANGE_START,
    PROBE_AUTH_REQUIRED,
    SECRET_TOKEN,
    SINGLE_TIER,
    WORKER_BIND_HOST,
    WORKER_PORT_MAX,
    validate_secret_token,
)
from .endpoints import scan_and_import_endpoints
from .file_tree import cleanup_instance_resources
from .gossip import GossipMesh, GossipPayload, InstanceState
from .hooks import (
    InstanceLifecycleMeta,
    LoadTracker,
    load_orchestrator_hook,
    pascalize_slug,
    slugify_module_name,
)
from .mesh import get_bound_socket
from .mock_generator import generate_mock_from_schema


def get_repo_root(path: Path) -> Path:
    curr = path.resolve()
    while curr != curr.parent:
        if (
            (curr / ".git").exists()
            or (curr / "pyproject.toml").exists()
            or (curr / "src" / "config.py").exists()
            or (curr / "src" / "config.pyc").exists()
            or (curr / "backend" / "config.py").exists()
            or (curr / "backend" / "config.pyc").exists()
        ):
            return curr
        curr = curr.parent
    return path.parent.parent.parent.resolve()




def _resolve_effective_request_tier(
    requested_header: Optional[str],
    active_tier: str,
    *,
    single_tier: bool,
    disable_mock: bool,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Resolves `(tier, rejection_error)`.
    In production `single_tier=True` / `disable_mock=True` mode, strictly forbids `dev` and `mock` tiers.
    """
    if requested_header is None or not requested_header.strip():
        eff = "prod" if single_tier else active_tier.lower()
        if disable_mock and eff == "mock":
            eff = "prod"
        return eff, None

    tier = requested_header.strip().lower()
    if single_tier and tier == "dev":
        return None, "Tier 'dev' is disabled when MVP_SINGLE_TIER=true."
    if disable_mock and tier == "mock":
        return None, "Tier 'mock' is disabled in production mode (MVP_SINGLE_TIER=true / MVP_DISABLE_MOCK_TIER=true)."
    if tier not in ("prod", "dev", "mock"):
        if disable_mock:
            return None, f"Unsupported tier '{tier}' (mock fallback is disabled)."
        return "mock", None
    return tier, None


def _normalize_visibility(raw_val: Any, default: str = "public") -> str:
    """Нормализует видимость модуля или эндпоинта к 'public' либо 'private'."""
    if raw_val is None:
        return default
    val = str(raw_val).strip().lower()
    if val == "private":
        return "private"
    if val == "public":
        return "public"
    return default


def _is_private_contract_module(contract: Optional[Dict[str, Any]]) -> bool:
    """Проверяет, объявлен ли модуль приватным (visibility: private)."""
    if not isinstance(contract, dict):
        return False
    info = contract.get("info") or {}
    return _normalize_visibility(info.get("x-mvp-visibility"), default="public") == "private"


def _collect_referenced_schemas(node: Any, all_schemas: Dict[str, Any]) -> Set[str]:
    """Транзитивно находит все схемы `#/components/schemas/<Name>`, на которые ссылается дерево операций."""
    discovered: Set[str] = set()
    stack: List[Any] = [node]
    while stack:
        curr = stack.pop()
        if isinstance(curr, dict):
            ref = curr.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                schema_name = ref.split("/")[-1]
                if schema_name and schema_name not in discovered:
                    discovered.add(schema_name)
                    if schema_name in all_schemas:
                        stack.append(all_schemas[schema_name])
            for v in curr.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(curr, list):
            for item in curr:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return discovered


def _extract_public_paths_and_schemas(contract: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Возвращает только публичные пути и достижимые из них схемы OpenAPI.
    Если модуль объявлен с `visibility: private`, возвращает пустые словари (0 утечек наружу).
    """
    if not isinstance(contract, dict) or _is_private_contract_module(contract):
        return {}, {}

    raw_paths = contract.get("paths") or {}
    public_paths: Dict[str, Any] = {}
    had_private_ops = False

    for path_key, path_item in raw_paths.items():
        if not isinstance(path_item, dict):
            continue
        kept_methods: Dict[str, Any] = {}
        for method, op in path_item.items():
            if not isinstance(op, dict):
                kept_methods[method] = copy.deepcopy(op)
                continue
            op_vis = _normalize_visibility(op.get("x-mvp-visibility"), default="public")
            if op_vis == "private":
                had_private_ops = True
                continue
            cleaned_op = copy.deepcopy(op)
            cleaned_op.pop("x-mvp-visibility", None)
            kept_methods[method] = cleaned_op
        if any(isinstance(v, dict) for v in kept_methods.values()):
            public_paths[path_key] = kept_methods

    if not public_paths:
        return {}, {}

    all_schemas = copy.deepcopy(((contract.get("components") or {}).get("schemas")) or {})
    if not had_private_ops:
        return public_paths, all_schemas

    needed = _collect_referenced_schemas(public_paths, all_schemas)
    filtered_schemas = {s_name: s_def for s_name, s_def in all_schemas.items() if s_name in needed}
    return public_paths, filtered_schemas


def _compute_contract_id(manifest_obj: dict, title: str, ep_names_for_hash: set[str]) -> str:
    explicit_env = os.environ.get("MVP_CONTRACT_ID", "").strip()
    if explicit_env:
        return explicit_env
    explicit_manifest = str(manifest_obj.get("id") or manifest_obj.get("slug") or "").strip()
    if explicit_manifest:
        return explicit_manifest
    slug = slugify_module_name(title)
    ep_sig = ",".join(sorted(ep_names_for_hash))
    short_hash = hashlib.sha256(f"{title}::{ep_sig}".encode("utf-8")).hexdigest()[:6]
    return f"{slug}-{short_hash}"


def _detect_physical_instance_url(port_num: int, fallback_base_url: str) -> str:
    explicit_inst_url = os.environ.get("MVP_INSTANCE_URL", "").strip().rstrip("/")
    if explicit_inst_url:
        return explicit_inst_url
    pod_ip = os.environ.get("MVP_POD_IP", "").strip()
    if pod_ip:
        return f"http://{pod_ip}:{port_num}"
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        try:
            host_ip = socket.gethostbyname(socket.gethostname())
            if host_ip and not host_ip.startswith("127."):
                return f"http://{host_ip}:{port_num}"
        except Exception:
            pass
    return fallback_base_url.rstrip("/")


def _extract_manifest_x_extensions(manifest_obj: Dict[str, Any]) -> Dict[str, Any]:
    """Извлекает любые кастомные поля OpenAPI 3.0 `x-*` верхнего уровня манифеста."""
    ext: Dict[str, Any] = {}
    if not isinstance(manifest_obj, dict):
        return ext
    nested = manifest_obj.get("openapi_extensions")
    if isinstance(nested, dict):
        for k, v in nested.items():
            if isinstance(k, str) and k.startswith("x-"):
                ext[k] = copy.deepcopy(v)
    for k, v in manifest_obj.items():
        if isinstance(k, str) and k.startswith("x-"):
            ext[k] = copy.deepcopy(v)
    return ext


def _extract_manifest_group(manifest_obj: Dict[str, Any]) -> Optional[str]:
    """Extracts the optional module `group` string from a YAML manifest."""
    if not isinstance(manifest_obj, dict):
        return None
    raw_group = manifest_obj.get("group")
    if isinstance(raw_group, str) and raw_group.strip():
        return raw_group.strip()
    nested = manifest_obj.get("openapi_extensions")
    if isinstance(nested, dict):
        nested_group = nested.get("x-module-group")
        if isinstance(nested_group, str) and nested_group.strip():
            return nested_group.strip()
    ext_group = manifest_obj.get("x-module-group")
    if isinstance(ext_group, str) and ext_group.strip():
        return ext_group.strip()
    return None


def _rewrite_schema_refs(obj: Any, rename_map: Dict[str, str]) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "$ref" and isinstance(v, str) and v.startswith("#/components/schemas/"):
                old_name = v.split("/")[-1]
                new_name = rename_map.get(old_name, old_name)
                out[k] = f"#/components/schemas/{new_name}"
            else:
                out[k] = _rewrite_schema_refs(v, rename_map)
        return out
    if isinstance(obj, list):
        return [_rewrite_schema_refs(item, rename_map) for item in obj]
    return obj


def _resolve_state_contract_id(state: InstanceState) -> str:
    if getattr(state, "contract_id", ""):
        return state.contract_id
    info = (state.contract or {}).get("info") or {}
    if info.get("x-contract-id"):
        return str(info["x-contract-id"])
    if info.get("x-module-slug"):
        return str(info["x-module-slug"])
    title = str(info.get("title") or "Unknown Module")
    paths = set(((state.contract or {}).get("paths") or {}).keys())
    clean_eps = {p.lstrip("/") for p in paths}
    return _compute_contract_id({}, title, clean_eps)


def build_deduplicated_integration_openapi(
    registry: Dict[str, InstanceState],
    gateway_server_url: str,
    orchestrator_hook,
    openapi_cfg: Optional[Dict[str, Any]] = None,
    namespace_mode: str = INTEGRATION_NAMESPACE_MODE,
) -> Dict[str, Any]:
    """
    Собирает строгий внешний OpenAPI 3.0.3 контракт (/integration):
      - Исключает модули и эндпоинты с `visibility: private` (включая их внутренние схемы).
      - Дедуплицирует реплики одного модуля (contract_id / module_slug).
      - Устраняет коллизии имен схем и путей, полностью сохраняя все кастомные расширения `x-*`.
    """
    openapi_cfg = openapi_cfg or {}
    info_block: Dict[str, Any] = {
        "title": openapi_cfg.get("title", OPENAPI_TITLE),
        "version": openapi_cfg.get("version", OPENAPI_VERSION),
        "description": openapi_cfg.get("description", OPENAPI_DESCRIPTION),
    }
    for k, v in openapi_cfg.items():
        if isinstance(k, str) and k.startswith("x-"):
            info_block[k] = copy.deepcopy(v)

    global_schema: Dict[str, Any] = {
        "openapi": openapi_cfg.get("openapi_version", OPENAPI_SPEC_VERSION),
        "info": info_block,
        "servers": [
            {
                "url": gateway_server_url,
                "description": "Mesh Global Gateway",
            }
        ],
        "tags": [],
        "paths": {},
        "components": {"schemas": {}},
    }

    representatives: Dict[str, Tuple[str, str, InstanceState, Dict[str, Any], Dict[str, Any], int]] = {}
    for _, state in registry.items():
        if getattr(state, "status", "active") == "dead" or not state.contract:
            continue
        pub_paths, pub_schemas = _extract_public_paths_and_schemas(state.contract)
        if not pub_paths:
            continue

        info = state.contract.get("info", {})
        mod_title = info.get("title", "Unknown Module")
        cid = _resolve_state_contract_id(state)
        mod_slug = info.get("x-module-slug") or slugify_module_name(cid or mod_title)

        if cid not in representatives:
            representatives[cid] = (mod_title, mod_slug, state, pub_paths, pub_schemas, 1)
        else:
            prev_title, prev_slug, prev_state, prev_paths, prev_schemas, prev_count = representatives[cid]
            if (len(pub_paths), state.heartbeat) > (len(prev_paths), prev_state.heartbeat):
                representatives[cid] = (mod_title, mod_slug, state, pub_paths, pub_schemas, prev_count + 1)
            else:
                representatives[cid] = (prev_title, prev_slug, prev_state, prev_paths, prev_schemas, prev_count + 1)

    raw_path_counts: Dict[str, int] = {}
    raw_schema_counts: Dict[str, int] = {}
    for _, (_, _, _, rep_paths, rep_schemas, _) in representatives.items():
        for p_key in rep_paths.keys():
            raw_path_counts[p_key] = raw_path_counts.get(p_key, 0) + 1
        for s_name in rep_schemas.keys():
            raw_schema_counts[s_name] = raw_schema_counts.get(s_name, 0) + 1

    for cid in sorted(representatives.keys()):
        mod_title, mod_slug, rep_state, mod_paths, mod_schemas, _ = representatives[cid]
        contract = rep_state.contract
        mod_info = contract.get("info", {})
        pascal_prefix = pascalize_slug(mod_slug)
        safe_op_prefix = mod_slug.replace("-", "_")

        tag_entry: Dict[str, Any] = {
            "name": mod_title,
            "description": mod_info.get("description", ""),
            "x-contract-id": cid,
            "x-module-slug": mod_slug,
        }
        for k, v in mod_info.items():
            if isinstance(k, str) and k.startswith("x-") and k != "x-mvp-visibility" and k not in tag_entry:
                tag_entry[k] = copy.deepcopy(v)
        global_schema["tags"].append(tag_entry)

        schema_rename_map: Dict[str, str] = {}
        for s_name in mod_schemas.keys():
            if namespace_mode == "always" or raw_schema_counts.get(s_name, 0) > 1:
                schema_rename_map[s_name] = f"{pascal_prefix}_{s_name}"
            else:
                schema_rename_map[s_name] = s_name

        for s_name, s_def in mod_schemas.items():
            target_s_name = schema_rename_map[s_name]
            global_schema["components"]["schemas"][target_s_name] = _rewrite_schema_refs(
                copy.deepcopy(s_def), schema_rename_map
            )

        mod_server_url = (
            orchestrator_hook.resolve_module_server_url(
                module_title=mod_title,
                module_slug=mod_slug,
                fallback_gateway_url=gateway_server_url,
            )
            if orchestrator_hook is not None
            else None
        )

        for path_key, path_item in mod_paths.items():
            clean_ep = path_key.lstrip("/")
            use_ns = (
                namespace_mode == "always"
                or (namespace_mode == "on_conflict" and raw_path_counts.get(path_key, 0) > 1)
            )
            exposed_path = f"/{mod_slug}/{clean_ep}" if use_ns else f"/{clean_ep}"

            rewritten_item = _rewrite_schema_refs(copy.deepcopy(path_item), schema_rename_map)

            for method, op in rewritten_item.items():
                if not isinstance(op, dict):
                    continue
                if "tags" not in op:
                    op["tags"] = [mod_title]
                safe_ep = re.sub(r"[^a-zA-Z0-9_]+", "_", clean_ep).strip("_").lower()
                op["operationId"] = f"{safe_op_prefix}__{safe_ep}_{method.lower()}"
                op["x-mvp-module"] = mod_title
                op["x-mvp-module-slug"] = mod_slug
                op["x-contract-id"] = cid
                raw_mod_group = mod_info.get("x-module-group") or mod_info.get("group")
                if isinstance(raw_mod_group, str) and raw_mod_group.strip():
                    op["x-mvp-module-group"] = raw_mod_group.strip()
                if mod_server_url:
                    op["servers"] = [{"url": mod_server_url, "description": f"{mod_title} Service"}]

            global_schema["paths"][exposed_path] = rewritten_item

    return global_schema


def build_coalesced_manager_openapi(
    registry: Dict[str, InstanceState],
    local_instance_id: Optional[str] = None,
    local_inflight: int = 0,
    include_private: bool = False,
) -> Dict[str, Any]:
    """
    Собирает коалесцированный контракт `/openapi` для UI-менеджера (по умолчанию `include_private=False` —
    только публичные модули и эндпоинты) и для внутреннего mesh SDK (`include_private=True` — включая
    модули и эндпоинты с `visibility: private` и их реплики `instances[]`).
    """
    global_schema: Dict[str, Any] = {
        "title": MANAGER_OPENAPI_TITLE,
        "modules": [],
        "components": {"schemas": {}},
    }
    grouped: Dict[str, Dict[str, Any]] = {}

    for i_id, state in registry.items():
        if getattr(state, "status", "active") == "dead" or not state.contract:
            continue

        mod_vis = "private" if _is_private_contract_module(state.contract) else "public"
        if include_private:
            state_paths = copy.deepcopy(state.contract.get("paths") or {})
            state_schemas = copy.deepcopy(((state.contract.get("components") or {}).get("schemas")) or {})
        else:
            if mod_vis == "private":
                continue
            state_paths, state_schemas = _extract_public_paths_and_schemas(state.contract)
            if not state_paths:
                continue

        cid = _resolve_state_contract_id(state)
        info = state.contract.get("info", {})
        mod_slug = info.get("x-module-slug") or slugify_module_name(info.get("title", "Unknown Module"))
        inst_load = (
            max(0, int(local_inflight))
            if (local_instance_id and i_id == local_instance_id)
            else max(0, int(getattr(state, "active_requests", 0) or 0))
        )
        phys_url = (getattr(state, "instance_url", "") or state.base_url).rstrip("/")
        svc_url = state.base_url.rstrip("/")

        inst_descriptor = {
            "instance_id": i_id,
            "instance_url": phys_url,
            "base_url": svc_url,
            "active_requests": inst_load,
            "heartbeat": state.heartbeat,
            "active_tier": info.get("x-active-tier", DEFAULT_TIER),
            "status": getattr(state, "status", "active"),
        }

        if cid not in grouped:
            raw_mod_group = info.get("x-module-group") or info.get("group")
            mod_group = raw_mod_group.strip() if isinstance(raw_mod_group, str) and raw_mod_group.strip() else None
            mod_extensions = {
                k: copy.deepcopy(v)
                for k, v in info.items()
                if isinstance(k, str) and k.startswith("x-") and (include_private or k != "x-mvp-visibility")
            }
            if mod_group and "x-module-group" not in mod_extensions:
                mod_extensions["x-module-group"] = mod_group
            grouped[cid] = {
                "instance_id": cid,
                "contract_id": cid,
                "module_slug": mod_slug,
                "group": mod_group,
                "visibility": mod_vis,
                "title": info.get("title", "Unknown Module"),
                "subtitle": info.get("description", ""),
                "contract_path": info.get("x-contract-path", ""),
                "active_tier": info.get("x-active-tier", DEFAULT_TIER),
                "base_url": svc_url,
                "replica_count": 0,
                "active_requests": 0,
                "instances": [],
                "openapi_extensions": mod_extensions,
                "endpoints": copy.deepcopy(state_paths),
            }
            for ext_k, ext_v in mod_extensions.items():
                if ext_k not in grouped[cid]:
                    grouped[cid][ext_k] = copy.deepcopy(ext_v)

        entry = grouped[cid]
        entry["instances"].append(inst_descriptor)
        entry["replica_count"] = len(entry["instances"])
        entry["active_requests"] += inst_load

        for p_k, p_v in state_paths.items():
            if p_k not in entry["endpoints"]:
                entry["endpoints"][p_k] = copy.deepcopy(p_v)

        if entry["base_url"] == entry["instances"][0]["instance_url"] and len(entry["instances"]) > 1:
            least_loaded = min(entry["instances"], key=lambda x: (x["active_requests"], x["instance_id"]))
            entry["base_url"] = least_loaded["instance_url"]

        for schema_name, schema_def in state_schemas.items():
            global_schema["components"]["schemas"][schema_name] = copy.deepcopy(schema_def)

    for cid in sorted(grouped.keys(), key=lambda k: grouped[k]["title"]):
        grouped[cid]["instances"].sort(key=lambda x: x["instance_id"])
        global_schema["modules"].append(grouped[cid])

    return global_schema


def _state_allows_endpoint(state: InstanceState, ep_name: str, allow_private: bool) -> bool:
    """Проверяет, разрешен ли вызов эндпоинта на узле mesh с учетом флага allow_private."""
    if not state.contract:
        return False
    paths = state.contract.get("paths") or {}
    path_item = paths.get(f"/{ep_name}")
    if not isinstance(path_item, dict):
        return False
    if allow_private:
        return True
    if _is_private_contract_module(state.contract):
        return False
    return any(
        isinstance(op, dict) and _normalize_visibility(op.get("x-mvp-visibility"), default="public") == "public"
        for op in path_item.values()
    )


def _run_autorouter_entrypoint() -> None:
    validate_secret_token()
    api_key_header = APIKeyHeader(name=API_KEY_HEADER_NAME, auto_error=True)
    optional_api_key_header = APIKeyHeader(name=API_KEY_HEADER_NAME, auto_error=False)
    console = Console(force_terminal=True, width=CONSOLE_WIDTH)

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("manifest_path")
    parser.add_argument("instance_id")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--worker-port", type=int)
    parser.add_argument("--worker-fd", type=int)
    parser.add_argument("--gateway-port", type=int)
    parser.add_argument("--tier", type=str, default=DEFAULT_TIER)
    args, _ = parser.parse_known_args()

    manifest_path = Path(args.manifest_path).resolve()
    instance_id = args.instance_id
    component_dir = manifest_path.parent

    async def verify_api_key(api_key: str = Security(api_key_header)):
        if not secrets.compare_digest(api_key.encode("utf-8"), SECRET_TOKEN.encode("utf-8")):
            raise HTTPException(status_code=403, detail="Invalid API Key")

    def _make_conditional_auth_dep(require_auth: bool):
        async def _dep(api_key: Optional[str] = Security(optional_api_key_header)):
            if not require_auth:
                return
            if not api_key or not secrets.compare_digest(
                api_key.encode("utf-8"), SECRET_TOKEN.encode("utf-8")
            ):
                raise HTTPException(status_code=403, detail="Invalid API Key")

        return _dep

    verify_probe_auth = _make_conditional_auth_dep(PROBE_AUTH_REQUIRED)
    verify_load_auth = _make_conditional_auth_dep(LOAD_AUTH_REQUIRED)
    verify_metrics_auth = _make_conditional_auth_dep(METRICS_AUTH_REQUIRED)

    component_root = str(get_repo_root(manifest_path))
    with manifest_path.open("r", encoding="utf-8") as f:
        manifest = yaml.safe_load(f) or {}

    component_title = manifest.get("title", manifest.get("name", DEFAULT_COMPONENT_NAME))
    component_slug = manifest.get("slug") or slugify_module_name(component_title)
    component_subtitle = manifest.get("subtitle", manifest.get("description", ""))
    module_visibility = _normalize_visibility(manifest.get("visibility"), default="public")
    module_group = _extract_manifest_group(manifest)
    manifest_x_extensions = _extract_manifest_x_extensions(manifest)
    start_funcs = manifest.get("start", [])

    source_config = manifest.get("source", {})
    git_remote = source_config.get("remote", GIT_REMOTE)
    prod_branch = source_config.get("branch", DEFAULT_PROD_BRANCH)
    prod_commit = source_config.get("commit")

    dev_config = source_config.get("dev", {})
    if isinstance(dev_config, str):
        dev_branch = dev_config
    elif isinstance(dev_config, dict):
        dev_branch = dev_config.get("branch", DEFAULT_DEV_BRANCH)
    else:
        dev_branch = DEFAULT_DEV_BRANCH

    cors_origins = manifest.get("cors_origins", CORS_ORIGINS)
    raw_endpoints = manifest.get("endpoints", {})
    if isinstance(raw_endpoints, list):
        endpoints_config = {ep: {"visibility": module_visibility} for ep in raw_endpoints}
    elif isinstance(raw_endpoints, dict):
        endpoints_config = {}
        for ep_name, ep_cfg in raw_endpoints.items():
            cfg_copy = dict(ep_cfg) if isinstance(ep_cfg, dict) else {}
            eff_vis = (
                "private"
                if module_visibility == "private"
                else _normalize_visibility(cfg_copy.get("visibility"), default="public")
            )
            cfg_copy["visibility"] = eff_vis
            endpoints_config[ep_name] = cfg_copy
    else:
        endpoints_config = {}

    endpoint_visibilities: Dict[str, str] = {
        ep_name: (
            "private"
            if module_visibility == "private"
            else _normalize_visibility(cfg.get("visibility") if isinstance(cfg, dict) else None, default="public")
        )
        for ep_name, cfg in endpoints_config.items()
    }
    public_funcs = {name for name, vis in endpoint_visibilities.items() if vis == "public"}
    all_funcs = set(endpoints_config.keys())
    local_contract_id = _compute_contract_id(manifest, component_title, public_funcs or all_funcs)

    if args.worker:
        @asynccontextmanager
        async def worker_lifespan(app: FastAPI):
            async def _push_schema():
                for attempt in range(AUTOROUTER_SCHEMA_PUSH_ATTEMPTS):
                    await asyncio.sleep(AUTOROUTER_SCHEMA_PUSH_SLEEP_SEC)
                    try:
                        async with httpx.AsyncClient(timeout=AUTOROUTER_SCHEMA_PUSH_TIMEOUT_SEC) as client:
                            resp = await client.post(
                                f"http://{WORKER_BIND_HOST}:{args.gateway_port}/_sys/schema?tier={args.tier}",
                                json=app.openapi(),
                                headers={API_KEY_HEADER_NAME: SECRET_TOKEN},
                            )
                            if resp.status_code == 200:
                                print(f"INFO: Worker {args.tier.upper()} successfully pushed schema to Gateway.")
                                break
                    except Exception as e:
                        if attempt == AUTOROUTER_SCHEMA_PUSH_ATTEMPTS - 1:
                            print(
                                f"WARN: Worker {args.tier.upper()} failed to push schema after "
                                f"{AUTOROUTER_SCHEMA_PUSH_ATTEMPTS} attempts: {repr(e)}"
                            )

            asyncio.create_task(_push_schema())
            yield

        app = FastAPI(
            title=f"{component_title} ({args.tier.upper()})",
            lifespan=worker_lifespan,
            dependencies=[Depends(verify_api_key)],
        )
        scan_and_import_endpoints(
            component_dir,
            endpoints_config,
            start_funcs,
            app,
            component_root,
            default_visibility=module_visibility,
        )

        if args.worker_fd is not None:
            uvicorn.run(app, fd=args.worker_fd)
        else:
            uvicorn.run(app, host=WORKER_BIND_HOST, port=args.worker_port)
        return

    gateway_sock, port = get_bound_socket(
        host=GATEWAY_BIND_HOST,
        start=FIXED_PORT or PORT_RANGE_START,
        end=FIXED_PORT or PORT_RANGE_END,
    )
    base_url = (ADVERTISE_URL or f"http://{ADVERTISE_HOST}:{port}").rstrip("/")
    instance_url = _detect_physical_instance_url(port, base_url)

    state_box: Dict[str, Any] = {
        "active_tier": DEFAULT_TIER,
        "is_draining": False,
        "ready_notified": False,
        "last_worker_port": port,
    }

    lifecycle_meta = InstanceLifecycleMeta(
        instance_id=instance_id,
        module_title=component_title,
        module_slug=component_slug,
        base_url=base_url,
        bind_host=GATEWAY_BIND_HOST,
        port=port,
        active_tier=state_box["active_tier"],
        manifest_path=str(manifest_path),
        pid=os.getpid(),
    )
    orchestrator_hook = load_orchestrator_hook()
    load_tracker = LoadTracker()

    async def _on_gossip_topology_change(updated_registry: Dict[str, InstanceState]):
        lifecycle_meta.active_tier = state_box["active_tier"]
        await orchestrator_hook.on_mesh_topology_changed(lifecycle_meta, updated_registry)

    mesh = GossipMesh(
        instance_id=instance_id,
        base_url=base_url,
        instance_url=instance_url,
        contract_id=local_contract_id,
        on_registry_change=_on_gossip_topology_change,
    )

    workers: Dict[str, Dict[str, Any]] = (
        {"prod": {"process": None, "port": None, "active": False, "commit": "HEAD"}}
        if SINGLE_TIER
        else {
            "prod": {"process": None, "port": None, "active": False, "commit": "HEAD"},
            "dev": {"process": None, "port": None, "active": False, "commit": "HEAD"},
        }
    )
    schema_cache: Dict[str, Optional[Dict[str, Any]]] = {"prod": None, "dev": None}
    local_proxies: Dict[str, Any] = {}
    proxy_client = httpx.AsyncClient()
    git_lock = asyncio.Lock()
    _contract_memo: Dict[str, Any] = {"key": None, "val": None}

    def _current_inflight() -> int:
        return load_tracker.in_flight_total

    def _collect_sibling_loads() -> Dict[str, int]:
        now = time.time()
        sibling_loads: Dict[str, int] = {}
        cur_local = _current_inflight()
        for i_id, st in mesh.registry.items():
            if getattr(st, "status", "active") == "dead":
                continue
            if _resolve_state_contract_id(st) == local_contract_id:
                if i_id == instance_id:
                    sibling_loads[i_id] = cur_local
                elif (now - st.local_updated_at) <= 15.0:
                    sibling_loads[i_id] = max(0, int(getattr(st, "active_requests", 0) or 0))
        sibling_loads[instance_id] = cur_local
        return sibling_loads

    def build_local_contract() -> Dict[str, Any]:
        active_t = state_box["active_tier"]
        raw_src = schema_cache.get(active_t)
        if not raw_src and active_t == "mock":
            raw_src = schema_cache.get("prod")
        cache_key = (active_t, id(raw_src))
        if raw_src is not None and _contract_memo["key"] == cache_key and _contract_memo["val"] is not None:
            return _contract_memo["val"]

        schema = copy.deepcopy(raw_src) if raw_src is not None else copy.deepcopy(app.openapi())
        if "info" not in schema:
            schema["info"] = {}
        schema["info"]["title"] = component_title
        schema["info"]["description"] = component_subtitle
        schema["info"]["x-contract-id"] = local_contract_id
        schema["info"]["x-module-slug"] = component_slug
        schema["info"]["x-mvp-visibility"] = module_visibility
        schema["info"]["x-contract-path"] = str(manifest_path)
        schema["info"]["x-active-tier"] = active_t
        for ext_k, ext_v in manifest_x_extensions.items():
            schema["info"][ext_k] = copy.deepcopy(ext_v)
        if module_group:
            schema["info"]["x-module-group"] = module_group
        schema["info"].pop("version", None)

        filtered_paths = {}
        for path, path_item in schema.get("paths", {}).items():
            ep_name = path.lstrip("/")
            if ep_name in all_funcs and isinstance(path_item, dict):
                copied_item = copy.deepcopy(path_item)
                ep_vis = endpoint_visibilities.get(ep_name, module_visibility)
                for method_op in copied_item.values():
                    if isinstance(method_op, dict):
                        method_op["x-mvp-visibility"] = ep_vis
                filtered_paths[path] = copied_item
        schema["paths"] = filtered_paths
        if raw_src is not None:
            _contract_memo["key"] = cache_key
            _contract_memo["val"] = schema
        return schema

    def spawn_worker(tier: str = DEFAULT_TIER) -> None:
        last_wp = state_box["last_worker_port"]
        next_start = last_wp + 1 if last_wp < WORKER_PORT_MAX else port + 1
        worker_sock, worker_port = get_bound_socket(host=WORKER_BIND_HOST, start=next_start)
        state_box["last_worker_port"] = worker_port

        worker_fd = worker_sock.fileno()
        worker_sock.set_inheritable(True)

        cmd = [
            sys.executable,
            "-u",
            "-m",
            "mvp.autorouter",
            str(manifest_path),
            instance_id,
            "--worker",
            "--worker-port",
            str(worker_port),
            "--worker-fd",
            str(worker_fd),
            "--gateway-port",
            str(port),
            "--tier",
            tier,
        ]
        proc = subprocess.Popen(cmd, pass_fds=(worker_fd,), stdout=sys.stdout, stderr=sys.stderr, env=os.environ)
        worker_sock.close()

        workers[tier]["process"] = proc
        workers[tier]["port"] = worker_port
        workers[tier]["active"] = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await orchestrator_hook.on_gateway_started(lifecycle_meta)

        if not SINGLE_TIER:
            async with git_lock:
                if (component_dir / ".git").exists():
                    subprocess.run(["git", "fetch", "--all"], cwd=str(component_dir))
                    subprocess.run(["git", "checkout", dev_branch], cwd=str(component_dir))
                    subprocess.run(["git", "pull", git_remote, dev_branch], cwd=str(component_dir))
            spawn_worker(tier="dev")
            await asyncio.sleep(AUTOROUTER_LIFESPAN_DEV_SLEEP_SEC)

            async with git_lock:
                if (component_dir / ".git").exists():
                    subprocess.run(["git", "checkout", prod_branch], cwd=str(component_dir))
                    subprocess.run(["git", "pull", git_remote, prod_branch], cwd=str(component_dir))
                    if prod_commit:
                        subprocess.run(["git", "checkout", prod_commit], cwd=str(component_dir))

        spawn_worker(tier="prod")
        for _ in range(25):
            if schema_cache.get("prod") is not None:
                break
            await asyncio.sleep(0.2)

        await mesh.bootstrap(get_local_contract_func=build_local_contract, get_load_func=_current_inflight)
        asyncio.create_task(mesh.gossip_loop(get_local_contract_func=build_local_contract, get_load_func=_current_inflight))
        asyncio.create_task(mesh.reaper_loop())
        try:
            yield
        finally:
            state_box["is_draining"] = True
            await orchestrator_hook.on_instance_draining(lifecycle_meta, load_tracker=load_tracker)
            await mesh.leave_network()
            await orchestrator_hook.on_instance_stopped(lifecycle_meta, registry=mesh.registry)
            for t, w_info in workers.items():
                if w_info.get("process"):
                    w_info["process"].terminate()
            await proxy_client.aclose()
            cleanup_instance_resources(instance_id, component_dir)
            print(f"[{instance_id}] Shutting down Gateway...")

    app = FastAPI(
        title=component_title,
        description=component_subtitle,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def resolve_mock(ep_name, mock_cfg):
        if "value" in mock_cfg:
            return mock_cfg["value"]
        if "path" in mock_cfg:
            mock_path = component_dir / mock_cfg["path"]
            try:
                with open(mock_path, "r", encoding="utf-8") as f:
                    if mock_path.suffix in [".yaml", ".yml"]:
                        return yaml.safe_load(f)
                    return json.load(f)
            except Exception as ex:
                return {"error": f"Failed to load mock from {mock_path}: {ex}"}

        if mock_cfg.get("type") == "auto":
            openapi = schema_cache.get("prod")
            if not openapi:
                return {"mock_status": "error", "notice": "No PROD schema available to generate mocks."}
            paths = openapi.get("paths", {})
            ep_path = f"/{ep_name}"
            if ep_path in paths and "post" in paths[ep_path]:
                responses = paths[ep_path]["post"].get("responses", {})
                if "200" in responses:
                    content = responses["200"].get("content", {})
                    if "application/json" in content:
                        response_schema = content["application/json"].get("schema", {})
                        components_schemas = openapi.get("components", {}).get("schemas", {})
                        return generate_mock_from_schema(response_schema, components_schemas)
            return {"mock_status": "auto-generated", "notice": "No Pydantic response model found for this endpoint"}
        return {}

    def make_proxy(ep_name, cfg):
        mock_cfg = cfg.get("mock") if isinstance(cfg, dict) else None
        raw_timeout = mock_cfg.get("timeout", MOCK_DEFAULT_TIMEOUT) if mock_cfg else MOCK_DEFAULT_TIMEOUT
        httpx_timeout = None if raw_timeout == 0 else float(raw_timeout)

        async def route_proxy(request: Request, response: Response):
            with load_tracker.track(ep_name) as track_ctx:
                if instance_id in mesh.registry:
                    mesh.registry[instance_id].active_requests = load_tracker.in_flight_total
                try:
                    tier, tier_err = _resolve_effective_request_tier(
                        request.headers.get("x-mvp-tier"),
                        state_box["active_tier"],
                        single_tier=SINGLE_TIER,
                        disable_mock=DISABLE_MOCK_TIER,
                    )
                    if tier_err or tier is None:
                        track_ctx.mark_error()
                        return JSONResponse(status_code=400, content={"detail": tier_err or "Invalid tier"})

                    async def fallback(err_msg: str, http_status: int = 502):
                        if DISABLE_MOCK_TIER:
                            return JSONResponse(status_code=http_status, content={"detail": err_msg})
                        console.print(f"[yellow]WARN: [MOCK TIER] /{ep_name} fallback triggered for tier '{tier}': {err_msg}[/yellow]")
                        response.headers["X-MVP-Mock-Fallback"] = "true"
                        response.headers["X-MVP-Original-Error"] = str(err_msg)
                        return resolve_mock(ep_name, mock_cfg) if mock_cfg else {"error": err_msg}

                    if tier == "mock":
                        return await fallback("Mock tier explicitly requested", http_status=400)

                    target_worker = workers.get(tier)
                    if not target_worker or not target_worker["port"] or not target_worker["active"]:
                        track_ctx.mark_error()
                        return await fallback(f"Target tier '{tier}' is not active or currently updating", http_status=503)

                    body = await request.body()
                    headers = {k: v for k, v in request.headers.items() if k.lower() not in ["host", "content-length"]}
                    headers[API_KEY_HEADER_NAME] = SECRET_TOKEN

                    resp = await proxy_client.request(
                        method=request.method,
                        url=f"http://{WORKER_BIND_HOST}:{target_worker['port']}/{ep_name}",
                        content=body,
                        headers=headers,
                        timeout=httpx_timeout,
                    )
                    if resp.status_code >= 500:
                        track_ctx.mark_error()
                        if mock_cfg and not DISABLE_MOCK_TIER:
                            return await fallback(f"{tier.upper()} worker returned HTTP {resp.status_code}", http_status=resp.status_code)
                    return Response(content=resp.content, status_code=resp.status_code, headers=dict(resp.headers))
                except httpx.TimeoutException as e:
                    track_ctx.mark_error()
                    return await fallback(f"Worker request timed out: {e}", http_status=504)
                except Exception as e:
                    track_ctx.mark_error()
                    return await fallback(str(e), http_status=502)
                finally:
                    if instance_id in mesh.registry:
                        mesh.registry[instance_id].active_requests = load_tracker.in_flight_total

        return route_proxy

    # Монтируем прокси для всех объявленных эндпоинтов модуля (включая private, защищенные X-API-Key),
    # чтобы внутренние вызовы mvp.call() между микросервисами mesh работали и учитывались в KEDA /_sys/load.
    for ep_name, ep_cfg in endpoints_config.items():
        is_pub = endpoint_visibilities.get(ep_name, module_visibility) == "public"
        proxy_fn = make_proxy(ep_name, ep_cfg)
        local_proxies[ep_name] = proxy_fn
        app.post(
            f"/{ep_name}",
            name=ep_name,
            include_in_schema=is_pub,
            dependencies=[Depends(verify_api_key)],
        )(proxy_fn)
        app.post(
            f"/{component_slug}/{ep_name}",
            include_in_schema=False,
            dependencies=[Depends(verify_api_key)],
        )(proxy_fn)

    @app.get("/_sys/health", include_in_schema=False, dependencies=[Depends(verify_probe_auth)])
    async def sys_health():
        return {
            "status": "draining" if state_box["is_draining"] else "ok",
            "component": component_title,
            "module": component_title,
            "module_slug": component_slug,
            "visibility": module_visibility,
            "contract_id": local_contract_id,
            "instance_id": instance_id,
            "active_tier": state_box["active_tier"],
        }

    @app.get("/_sys/ready", include_in_schema=False, dependencies=[Depends(verify_probe_auth)])
    async def sys_ready():
        active_t = state_box["active_tier"]
        is_ready = (not state_box["is_draining"]) and (
            active_t == "mock" or bool(workers.get(active_t, {}).get("active"))
        )
        payload = {
            "ready": is_ready,
            "draining": state_box["is_draining"],
            "component": component_title,
            "module": component_title,
            "module_slug": component_slug,
            "visibility": module_visibility,
            "contract_id": local_contract_id,
            "instance_id": instance_id,
            "active_tier": active_t,
        }
        return JSONResponse(status_code=200 if is_ready else 503, content=payload)

    @app.get("/_sys/load", include_in_schema=False, dependencies=[Depends(verify_load_auth)])
    async def sys_load():
        is_ready = bool(workers.get("prod", {}).get("active")) or state_box["active_tier"] == "mock"
        lifecycle_meta.active_tier = state_box["active_tier"]
        sibling_loads = _collect_sibling_loads()
        total_module_active = sum(sibling_loads.values())
        snap = load_tracker.snapshot(
            meta=lifecycle_meta,
            is_ready=is_ready,
            is_draining=state_box["is_draining"],
            module_active_replicas=len(sibling_loads),
        )
        snap.update(
            {
                "active_requests": total_module_active,
                "local_active_requests": _current_inflight(),
                "component": component_title,
                "visibility": module_visibility,
                "contract_id": local_contract_id,
                "instance_url": instance_url,
                "replica_count": len(sibling_loads),
                "instances": sibling_loads,
            }
        )
        return snap

    @app.get(
        "/_sys/metrics",
        include_in_schema=False,
        response_class=PlainTextResponse,
        dependencies=[Depends(verify_metrics_auth)],
    )
    async def sys_metrics():
        is_ready = bool(workers.get("prod", {}).get("active")) or state_box["active_tier"] == "mock"
        lifecycle_meta.active_tier = state_box["active_tier"]
        sibling_loads = _collect_sibling_loads()
        body = load_tracker.to_prometheus(
            meta=lifecycle_meta,
            is_ready=is_ready,
            is_draining=state_box["is_draining"],
            module_active_replicas=len(sibling_loads),
        )
        return Response(content=body, media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.post("/_sys/switch", include_in_schema=False, dependencies=[Depends(verify_api_key)])
    async def sys_switch(request: Request):
        data = await request.json()
        target = str(data.get("tier", DEFAULT_TIER)).strip().lower()
        if SINGLE_TIER and target == "dev":
            return JSONResponse(status_code=409, content={"detail": "Tier 'dev' is disabled when MVP_SINGLE_TIER=true."})
        if DISABLE_MOCK_TIER and target == "mock":
            return JSONResponse(status_code=409, content={"detail": "Tier 'mock' is disabled when MVP_SINGLE_TIER=true / MVP_DISABLE_MOCK_TIER=true."})
        if target in ["prod", "dev", "mock"]:
            state_box["active_tier"] = target
            lifecycle_meta.active_tier = target
        return {"status": f"Active tier switched to {state_box['active_tier']}"}

    @app.post("/_sys/update_dev", include_in_schema=False, dependencies=[Depends(verify_api_key)])
    async def sys_update_dev():
        if SINGLE_TIER or "dev" not in workers:
            return JSONResponse(status_code=409, content={"detail": "Tier 'dev' is disabled when MVP_SINGLE_TIER=true."})
        workers["dev"]["active"] = False
        if workers["dev"]["process"]:
            workers["dev"]["process"].terminate()
            workers["dev"]["process"].wait()

        async with git_lock:
            if (component_dir / ".git").exists():
                subprocess.run(["git", "fetch", "--all"], cwd=str(component_dir))
                subprocess.run(["git", "checkout", dev_branch], cwd=str(component_dir))
                subprocess.run(["git", "pull", git_remote, dev_branch], cwd=str(component_dir))

        spawn_worker(tier="dev")
        await asyncio.sleep(AUTOROUTER_UPDATE_DEV_SLEEP_SEC)

        async with git_lock:
            if (component_dir / ".git").exists():
                subprocess.run(["git", "checkout", prod_branch], cwd=str(component_dir))
                if prod_commit:
                    subprocess.run(["git", "checkout", prod_commit], cwd=str(component_dir))

        return {"status": f"dev worker updated from {dev_branch}"}

    @app.post("/_sys/update_prod", include_in_schema=False, dependencies=[Depends(verify_api_key)])
    async def sys_update_prod():
        workers["prod"]["active"] = False
        if workers["prod"]["process"]:
            workers["prod"]["process"].terminate()
            workers["prod"]["process"].wait()

        async with git_lock:
            if (component_dir / ".git").exists():
                subprocess.run(["git", "fetch", "--all"], cwd=str(component_dir))
                subprocess.run(["git", "checkout", prod_branch], cwd=str(component_dir))
                subprocess.run(["git", "pull", git_remote, prod_branch], cwd=str(component_dir))
                if prod_commit:
                    subprocess.run(["git", "checkout", prod_commit], cwd=str(component_dir))

        spawn_worker(tier="prod")
        return {"status": f"prod worker updated from {prod_branch}"}

    @app.post("/_sys/schema", include_in_schema=False, dependencies=[Depends(verify_api_key)])
    async def sys_schema(request: Request, tier: str = DEFAULT_TIER):
        schema_cache[tier] = await request.json()
        _contract_memo["key"] = None
        if tier in workers:
            workers[tier]["active"] = True
        if tier == "prod" and not state_box["ready_notified"]:
            state_box["ready_notified"] = True
            mesh._update_self_state(build_local_contract(), active_requests=_current_inflight())
            await orchestrator_hook.on_instance_ready(lifecycle_meta, mesh.registry)
        return {"status": f"schema received for {tier}"}

    @app.post("/contract", include_in_schema=(module_visibility == "public"), dependencies=[Depends(verify_api_key)])
    async def intro_manifest(response: Response, request: Request):
        await request.body()
        response.headers["X-Mesh-Version"] = MESH_PROTOCOL_VERSION
        full_local = build_local_contract()
        is_internal_mesh = request.headers.get("x-mesh-version") == MESH_PROTOCOL_VERSION
        if module_visibility == "private" or is_internal_mesh:
            return full_local
        pub_paths, pub_schemas = _extract_public_paths_and_schemas(full_local)
        sanitized = copy.deepcopy(full_local)
        sanitized["paths"] = pub_paths
        if "components" in sanitized and isinstance(sanitized["components"], dict):
            sanitized["components"]["schemas"] = pub_schemas
        if "info" in sanitized and isinstance(sanitized["info"], dict):
            sanitized["info"].pop("x-mvp-visibility", None)
        return sanitized

    @app.post("/_gossip", include_in_schema=False, dependencies=[Depends(verify_api_key)])
    async def receive_gossip(payload: GossipPayload, request: Request):
        if request.headers.get("x-mesh-version") != MESH_PROTOCOL_VERSION:
            raise HTTPException(status_code=426, detail="Incompatible mesh protocol version")
        mesh.merge_registry(payload.registry, incoming_tombstones=payload.tombstones)
        return {
            "status": "ok",
            "sender_id": mesh.instance_id,
            "registry": {i_id: st.model_dump() for i_id, st in mesh.registry.items()},
            "tombstones": {t_id: tb.model_dump() for t_id, tb in mesh.get_active_tombstones().items()},
        }

    @app.post("/syslog", include_in_schema=(module_visibility == "public"), response_class=PlainTextResponse, dependencies=[Depends(verify_api_key)])
    def get_log():
        result = subprocess.run(["mvp", "log", instance_id], capture_output=True, text=True)
        return result.stdout

    @app.post("/syslog-stream", include_in_schema=(module_visibility == "public"), dependencies=[Depends(verify_api_key)])
    def stream_log():
        process = subprocess.Popen(["mvp", "log", instance_id, "-f"], stdout=subprocess.PIPE)

        def event_stream():
            for line in iter(process.stdout.readline, b""):
                yield line.decode("utf-8")

        return StreamingResponse(event_stream(), media_type="text/plain")

    @app.api_route("/network", methods=["GET", "POST"], include_in_schema=False, dependencies=[Depends(verify_api_key)])
    def get_global_network():
        if instance_id in mesh.registry:
            mesh.registry[instance_id].active_requests = _current_inflight()
        return {i_id: state.model_dump() for i_id, state in mesh.registry.items()}

    @app.api_route("/openapi", methods=["GET", "POST"], dependencies=[Depends(verify_api_key)])
    async def get_global_openapi(request: Request, include_private: bool = False):
        """
        Верхнеуровневый коалесцированный контракт для фронтенда и сервисов:
        по умолчанию возвращает только публичные модули и эндпоинты;
        при внутреннем запросе с заголовком X-Mesh-Version и include_private=true включает и приватные модули.
        """
        if instance_id in mesh.registry:
            mesh.registry[instance_id].active_requests = _current_inflight()

        want_private = bool(include_private) or (
            request.headers.get("x-mvp-include-private", "").strip().lower() in ("1", "true", "yes")
        )
        if not want_private and request.method == "POST":
            try:
                raw_body = await request.body()
                if raw_body:
                    parsed_body = json.loads(raw_body)
                    if isinstance(parsed_body, dict) and parsed_body.get("include_private") is True:
                        want_private = True
            except Exception:
                pass

        effective_include_private = want_private and (
            request.headers.get("x-mesh-version") == MESH_PROTOCOL_VERSION
        )
        return build_coalesced_manager_openapi(
            registry=mesh.registry,
            local_instance_id=instance_id,
            local_inflight=_current_inflight(),
            include_private=effective_include_private,
        )

    @app.api_route("/integration", methods=["GET", "POST"], dependencies=[Depends(verify_api_key)])
    def get_strict_openapi(request: Request):
        gateway_url = orchestrator_hook.resolve_public_gateway_url(
            str(request.base_url).rstrip("/"), lifecycle_meta
        )
        return build_deduplicated_integration_openapi(
            registry=mesh.registry,
            gateway_server_url=gateway_url,
            orchestrator_hook=orchestrator_hook,
            openapi_cfg=manifest.get("openapi", {}),
            namespace_mode=INTEGRATION_NAMESPACE_MODE,
        )

    def _collect_mesh_candidates(
        raw_path: str,
        requested_module: Optional[str],
        allow_private: bool = False,
    ) -> List[Tuple[str, InstanceState, str, int]]:
        clean = raw_path.strip("/")
        if not clean:
            return []

        req_mod_slug = slugify_module_name(requested_module) if requested_module else None
        parts = clean.split("/", 1)
        candidates: List[Tuple[str, InstanceState, str, int]] = []

        if len(parts) == 2 and not req_mod_slug:
            cand_slug, cand_ep = parts[0].lower(), parts[1]
            for i_id, state in mesh.registry.items():
                if getattr(state, "status", "active") == "dead" or not state.contract:
                    continue
                info = state.contract.get("info", {})
                cid = _resolve_state_contract_id(state)
                node_slug = info.get("x-module-slug") or slugify_module_name(info.get("title", ""))
                if (node_slug == cand_slug or cid.lower() == cand_slug) and _state_allows_endpoint(
                    state, cand_ep, allow_private=allow_private
                ):
                    load_v = _current_inflight() if i_id == instance_id else max(0, int(getattr(state, "active_requests", 0) or 0))
                    candidates.append((i_id, state, cand_ep, load_v))
            if candidates:
                return candidates

        for i_id, state in mesh.registry.items():
            if getattr(state, "status", "active") == "dead" or not state.contract:
                continue
            info = state.contract.get("info", {})
            node_title = info.get("title", "")
            cid = _resolve_state_contract_id(state)
            node_slug = info.get("x-module-slug") or slugify_module_name(node_title)
            if req_mod_slug and req_mod_slug not in (node_slug, cid.lower()) and node_title.lower() != (requested_module or "").lower():
                continue
            if _state_allows_endpoint(state, clean, allow_private=allow_private):
                load_v = _current_inflight() if i_id == instance_id else max(0, int(getattr(state, "active_requests", 0) or 0))
                candidates.append((i_id, state, clean, load_v))

        return candidates

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"], include_in_schema=False, dependencies=[Depends(verify_api_key)])
    async def global_mesh_proxy(request: Request, response: Response, path: str):
        if path.startswith("_sys") or path in ["contract", "network", "openapi", "integration", "syslog", "syslog-stream"]:
            raise HTTPException(status_code=404, detail="Not found")

        requested_module = request.headers.get(MODULE_HEADER_NAME)
        allow_private = request.headers.get("x-mesh-version") == MESH_PROTOCOL_VERSION
        candidates = _collect_mesh_candidates(path, requested_module=requested_module, allow_private=allow_private)
        if not candidates:
            raise HTTPException(status_code=404, detail=f"Path /{path} not found in active mesh network")

        min_load = min(c[3] for c in candidates)
        least_loaded_pool = [(i_id, (st, ep)) for i_id, st, ep, ld in candidates if ld == min_load]
        lb_key = f"{requested_module or ''}:{path}"
        primary_pair = orchestrator_hook.select_replica(least_loaded_pool, key=lb_key)
        remaining = sorted(
            [(i_id, (st, ep), ld, random.random()) for i_id, st, ep, ld in candidates if i_id != primary_pair[0]],
            key=lambda x: (x[2], x[3]),
        )
        ordered_targets = [primary_pair] + [(i_id, pair) for i_id, pair, _, _ in remaining]

        body = await request.body()
        headers = {k: v for k, v in request.headers.items() if k.lower() not in ["host", "content-length"]}

        last_error: Optional[Exception] = None
        last_url: str = ""

        with load_tracker.track(f"mesh:{path}") as track_ctx:
            for chosen_id, (chosen_state, target_ep) in ordered_targets:
                if chosen_id == instance_id and target_ep in local_proxies:
                    return await local_proxies[target_ep](request, response)

                phys_u = (getattr(chosen_state, "instance_url", "") or chosen_state.base_url).rstrip("/")
                svc_u = chosen_state.base_url.rstrip("/")
                try_urls = [phys_u] + ([svc_u] if svc_u and svc_u != phys_u else [])

                for target_base in try_urls:
                    last_url = target_base
                    try:
                        resp = await proxy_client.request(
                            method=request.method,
                            url=f"{target_base}/{target_ep}",
                            content=body,
                            headers=headers,
                            params=request.query_params,
                            timeout=300.0,
                        )
                        if resp.status_code >= 500:
                            track_ctx.mark_error()
                        return Response(content=resp.content, status_code=resp.status_code, headers=dict(resp.headers))
                    except httpx.RequestError as exc:
                        last_error = exc
                        continue
                    except Exception as exc:
                        track_ctx.mark_error()
                        raise HTTPException(
                            status_code=502,
                            detail=f"Mesh Gateway Error (Target: {last_url}): {str(exc)}",
                        )

            track_ctx.mark_error()
            raise HTTPException(
                status_code=502,
                detail=f"Mesh Gateway Error (All {len(ordered_targets)} replica(s) unreachable, last={last_url}): {last_error}",
            )

    config = uvicorn.Config(app, loop="asyncio")
    server = uvicorn.Server(config)
    asyncio.run(server.serve(sockets=[gateway_sock]))


if __name__ == "__main__":
    _run_autorouter_entrypoint()
