import ast
import contextvars
import importlib.machinery
import importlib.util
import inspect
import marshal
import os
from pathlib import Path
import sys
import types
from typing import Any, Dict, get_type_hints

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import create_model
from rich.console import Console

from . import ast_processor
from .config import CONSOLE_WIDTH, DEFAULT_EXCLUDED_DIRS, EXCLUDE_FILE

CURRENT_REQUEST_HEADERS: contextvars.ContextVar[Dict[str, str]] = contextvars.ContextVar(
    "mvp_current_request_headers", default={}
)


def get_current_request_headers() -> Dict[str, str]:
    """Возвращает HTTP-заголовки текущего запроса в нижнем регистре внутри эндпоинта модуля."""
    return CURRENT_REQUEST_HEADERS.get() or {}


def get_excluded_dirs() -> set:
    excludes = set(DEFAULT_EXCLUDED_DIRS)
    exclude_file = EXCLUDE_FILE
    if exclude_file.exists():
        with open(exclude_file, "r", encoding="utf-8") as f:
            for line in f:
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    excludes.add(cleaned.strip("/"))
    return excludes


def _code_defines_func(code_obj: types.CodeType, allowed_funcs: set) -> bool:
    for const in code_obj.co_consts:
        if isinstance(const, types.CodeType) and const.co_name in allowed_funcs:
            return True
    if any(name in allowed_funcs for name in code_obj.co_names):
        return True
    return False


def find_candidate_files(component_dir, allowed_funcs):
    excludes = get_excluded_dirs()
    candidates = []

    for root, dirs, files in os.walk(component_dir):
        dirs[:] = [d for d in dirs if d not in excludes]
        file_set = set(files)

        for filename in sorted(files):
            if filename.endswith(".py"):
                path = os.path.join(root, filename)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        tree = ast.parse(f.read(), filename=path)
                        for node in ast.walk(tree):
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in allowed_funcs:
                                candidates.append(path)
                                break
                except Exception as e:
                    print(f"ERROR: Failed to parse {path}: {e}")
            elif filename.endswith(".pyc") and (filename[:-1] not in file_set):
                path = os.path.join(root, filename)
                try:
                    with open(path, "rb") as f:
                        raw = f.read()
                    code_obj = marshal.loads(raw[16:])
                    if isinstance(code_obj, types.CodeType) and _code_defines_func(code_obj, allowed_funcs):
                        candidates.append(path)
                except Exception as e:
                    print(f"ERROR: Failed to inspect bytecode {path}: {e}")

    return candidates


def load_module_from_ast(filepath, module_name, tree):
    code_obj = compile(tree, filename=filepath, mode="exec")
    module = types.ModuleType(module_name)
    module.__file__ = str(filepath)
    module.__name__ = module_name
    sys.modules[module_name] = module
    exec(code_obj, module.__dict__)
    return module


def process_and_load_module(filepath, component_root):
    file_dir = str(Path(filepath).parent.resolve())

    if component_root in sys.path:
        sys.path.remove(component_root)
    if file_dir in sys.path:
        sys.path.remove(file_dir)

    sys.path.insert(0, component_root)
    sys.path.insert(0, file_dir)

    rel_path = Path(filepath).resolve().relative_to(Path(component_root).resolve())
    module_name = "dynamic." + ".".join(rel_path.with_suffix("").parts)

    if str(filepath).endswith(".pyc"):
        loader = importlib.machinery.SourcelessFileLoader(module_name, str(filepath))
        spec = importlib.util.spec_from_loader(module_name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        loader.exec_module(module)
        return module

    with open(filepath, "r", encoding="utf-8") as f:
        source = f.read()

    tree = ast.parse(source, filename=filepath)
    check_ast_safe(tree, filepath)
    tree = ast_processor.process_tree(tree, filepath)
    return load_module_from_ast(filepath, module_name, tree)


def check_ast_safe(tree, filepath):
    console = Console(force_terminal=True, width=CONSOLE_WIDTH)
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Pass)):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            if isinstance(node.value, (ast.Constant, ast.List, ast.Dict, ast.Tuple)):
                continue
        try:
            offending_code = ast.unparse(node)
            console.print(f"[yellow]WARN: Unsafe global code in {filepath}:[/yellow]")
            console.print(f"\n[yellow][italic]{offending_code}[/italic][/yellow]\n")
        except Exception:
            console.print(f"[yellow]WARN: Unsafe global code in {filepath}: {node}[/yellow]")
        console.print("[yellow]WARN: Only imports, function definitions, and simple constant assignments are safe at the global level[/yellow]")
        return False
    return True


def _collect_operation_openapi_extra(ep_config: Any, func: Any, original_func: Any) -> Dict[str, Any]:
    """
    Собирает стандартные OpenAPI 3.0 Specification Extensions (`x-*`) для операции:
      1. Шорткат `visual` из YAML-манифеста (`x-visual-type`, `x-visual-title`, `x-visual-comment`).
      2. Любые ключи `x-*` и словарь `openapi_extra` из конфигурации эндпоинта в YAML-манифесте.
      3. Любые ключи из атрибута `__openapi_extra__`, навешенного декораторами на Python-функцию.
    """
    extra: Dict[str, Any] = {}
    if isinstance(ep_config, dict):
        vis = ep_config.get("visual")
        if isinstance(vis, dict):
            if vis.get("type") is not None:
                extra["x-visual-type"] = vis.get("type")
            if vis.get("title") is not None:
                extra["x-visual-title"] = vis.get("title")
            if vis.get("comment") is not None:
                extra["x-visual-comment"] = vis.get("comment")
        nested_extra = ep_config.get("openapi_extra")
        if isinstance(nested_extra, dict):
            for k, v in nested_extra.items():
                if isinstance(k, str) and (k.startswith("x-") or k in ("summary", "description", "tags", "deprecated")):
                    extra[k] = v
        for k, v in ep_config.items():
            if isinstance(k, str) and k.startswith("x-"):
                extra[k] = v

    for fn_obj in (original_func, func):
        fn_extra = getattr(fn_obj, "__openapi_extra__", None)
        if isinstance(fn_extra, dict):
            for k, v in fn_extra.items():
                if isinstance(k, str) and (k.startswith("x-") or k in ("summary", "description", "tags", "deprecated")):
                    extra[k] = v
    return extra


def scan_and_import_endpoints(
    component_dir: str,
    endpoints_config: dict,
    start_funcs: list,
    app: FastAPI,
    component_root: str,
    default_visibility: str = "public",
):
    @app.middleware("http")
    async def _capture_headers_middleware(request: Request, call_next):
        hdr_map = {k.lower(): v for k, v in request.headers.items()}
        if request.client and request.client.host and "x-client-ip" not in hdr_map:
            hdr_map["x-client-ip"] = request.client.host
        tok = CURRENT_REQUEST_HEADERS.set(hdr_map)
        try:
            return await call_next(request)
        finally:
            CURRENT_REQUEST_HEADERS.reset(tok)

    allowed_funcs = set(endpoints_config.keys())
    candidate_files = find_candidate_files(component_dir, allowed_funcs)
    modules = []

    console = Console(force_terminal=True, width=CONSOLE_WIDTH)
    activated_funcs = set()

    for filepath in candidate_files:
        module = process_and_load_module(filepath, component_root)
        if not module:
            print(f"ERROR: Skipping unsafe file {filepath}")
            continue

        modules.append(module)

        for fname in start_funcs:
            if hasattr(module, fname):
                try:
                    getattr(module, fname)()
                    print(f"INFO: Start function '{fname}' executed from {filepath}")
                except Exception as e:
                    console.print(f"[red]ERROR: Start function '{fname}' failed in {filepath}: {e}[/red]")
                    raise RuntimeError(f"Contract violation: start function '{fname}' failed in {filepath}: {e}")

        for name, func in inspect.getmembers(module, inspect.isfunction):
            if name in allowed_funcs:
                original_func = inspect.unwrap(func)
                try:
                    hints = get_type_hints(original_func, globalns=module.__dict__)
                except Exception as e:
                    print(f"WARN: Failed to evaluate type hints for {name}: {e}")
                    hints = {}

                sig = inspect.signature(original_func)
                fields = {}
                for param_name, param in sig.parameters.items():
                    ann = hints.get(param_name, Any)
                    default_val = param.default if param.default != inspect._empty else ...
                    fields[param_name] = (ann, default_val)
                Model = create_model(f"{name.title()}Input", **fields)
                response_model = hints.get("return", None)

                def make_endpoint(target_func, resp_model, ep_name, docstring, req_model=Model):
                    async def endpoint_handler(data: req_model):
                        payload_dict = data.model_dump() if hasattr(data, "model_dump") else data.dict()
                        if inspect.iscoroutinefunction(target_func):
                            return await target_func(**payload_dict)
                        return await run_in_threadpool(target_func, **payload_dict)

                    endpoint_handler.__annotations__ = {"data": req_model}
                    if resp_model:
                        endpoint_handler.__annotations__["return"] = resp_model
                    endpoint_handler.__name__ = ep_name
                    endpoint_handler.__doc__ = docstring
                    return endpoint_handler

                ep_config = endpoints_config.get(name, {})
                openapi_extra = _collect_operation_openapi_extra(ep_config, func, original_func)

                app.post(
                    f"/{name}",
                    name=name,
                    response_model=response_model,
                    openapi_extra=openapi_extra if openapi_extra else None,
                )(make_endpoint(func, response_model, name, original_func.__doc__))

                activated_funcs.add(name)
                if str(default_visibility).strip().lower() == "private":
                    vis_mode = "private"
                elif isinstance(ep_config, dict):
                    vis_mode = str(ep_config.get("visibility", default_visibility) or default_visibility).strip().lower()
                else:
                    vis_mode = default_visibility
                print(f"INFO: Endpoint /{name} activated from {filepath} (visibility: {vis_mode})")

    missing_funcs = allowed_funcs - activated_funcs
    for func_name in missing_funcs:
        console.print(f"[red]ERROR: Endpoint '{func_name}' is promised in contract, but missing in codebase[/red]")
        raise RuntimeError(f"Contract violation: endpoint '{func_name}' promised in contract, but missing in codebase")

    return modules
