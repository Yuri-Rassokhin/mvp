import ast
from pathlib import Path
import tempfile
import time
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp import ast_processor
from mvp.autorouter import _extract_manifest_x_extensions, build_deduplicated_integration_openapi
from mvp.bytecode_compiler import compile_tree_to_bytecode
from mvp.endpoints import get_current_request_headers, scan_and_import_endpoints
from mvp.gossip import GossipMesh, InstanceState, TombstoneRecord
from mvp.hooks import CloudNoOpHook, InstanceLifecycleMeta, LoadTracker


class TestMvpV020(unittest.TestCase):
    def test_ast_processor_preserves_class_init_none_return(self):
        code = """
class Helper:
    def __init__(self, x: int):
        self.x = x

def regular_endpoint(a: int):
    y = a + 1
"""
        tree = ast.parse(code)
        processed = ast_processor.process_tree(tree, "sample.py", ensure_return=True, default_return_value=200)
        ns = {}
        exec(compile(processed, "sample.py", "exec"), ns)
        h = ns["Helper"](42)
        self.assertEqual(h.x, 42)
        self.assertEqual(ns["regular_endpoint"](5), 200)

    def test_openapi_x_extensions_and_bytecode_only_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agents_dir = root / "agents" / "demo"
            agents_dir.mkdir(parents=True)
            (agents_dir / "worker_mod.py").write_text(
                """
from pydantic import BaseModel
from mvp.endpoints import get_current_request_headers

class CalcOut(BaseModel):
    total: float
    caller: str

def compute_price(base: float = 10.0) -> CalcOut:
    hdrs = get_current_request_headers()
    return CalcOut(total=base * 1.25, caller=hdrs.get("x-auth-user", "anon"))

compute_price.__openapi_extra__ = {
    "x-cc-formula-ports": [{"port_id": "tax_multiplier", "default_expression": "base * 1.25"}]
}
""",
                encoding="utf-8",
            )
            compiled_count = compile_tree_to_bytecode(root, apply_mvp_ast_on_agents=True)
            self.assertEqual(compiled_count, 1)
            self.assertEqual(len(list(root.rglob("*.py"))), 0)
            self.assertEqual(len(list(root.rglob("*.pyc"))), 1)

            app = FastAPI(title="Demo Pricing")
            ep_cfg = {
                "compute_price": {
                    "visibility": "public",
                    "visual": {"type": "Table", "title": "Pricing Table"},
                    "x-custom-domain": "finance",
                }
            }
            scan_and_import_endpoints(str(agents_dir), ep_cfg, [], app, str(root))
            schema = app.openapi()
            op = schema["paths"]["/compute_price"]["post"]
            self.assertEqual(op["x-visual-type"], "Table")
            self.assertEqual(op["x-custom-domain"], "finance")
            self.assertEqual(op["x-cc-formula-ports"][0]["port_id"], "tax_multiplier")

            client = TestClient(app)
            resp = client.post("/compute_price", json={"base": 20.0}, headers={"X-Auth-User": "alice@example.org"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"total": 25.0, "caller": "alice@example.org"})

    def test_two_tier_gossip_tombstone_and_integration_dedup(self):
        c1 = {
            "openapi": "3.0.3",
            "info": {"title": "Pricing Simulator", "x-contract-id": "pricing-simulator", "x-module-slug": "pricing-simulator", "x-module-intent": "simulation"},
            "paths": {
                "/simulate": {
                    "post": {
                        "responses": {"200": {"description": "ok"}},
                        "x-cc-formula-ports": [{"port_id": "loaded_cost"}],
                    }
                }
            },
            "components": {"schemas": {}},
        }
        m1 = GossipMesh("pod-1", "http://pricing-simulator:8500", "http://10.0.0.1:8500", "pricing-simulator")
        m1._update_self_state(c1, active_requests=2)

        now = time.time()
        m1.merge_registry(
            {
                "pod-2": InstanceState(
                    base_url="http://pricing-simulator:8500",
                    instance_url="http://10.0.0.2:8500",
                    contract_id="pricing-simulator",
                    contract=c1,
                    heartbeat=3,
                    local_updated_at=now,
                    active_requests=1,
                )
            }
        )
        self.assertEqual(len(m1.registry), 2)

        # Deduplicated OpenAPI 3.0.3 /integration coalesces pod-1 & pod-2 and preserves x-cc-formula-ports
        integ = build_deduplicated_integration_openapi(
            registry=m1.registry,
            gateway_server_url="https://api.example.com",
            orchestrator_hook=CloudNoOpHook(),
            openapi_cfg=_extract_manifest_x_extensions({"x-platform": "enterprise-mesh"}),
            namespace_mode="on_conflict",
        )
        self.assertEqual(integ["openapi"], "3.0.3")
        self.assertEqual(integ["info"]["x-platform"], "enterprise-mesh")
        self.assertIn("/simulate", integ["paths"])
        self.assertEqual(integ["paths"]["/simulate"]["post"]["x-cc-formula-ports"][0]["port_id"], "loaded_cost")
        self.assertEqual(len(integ["tags"]), 1)
        self.assertEqual(integ["tags"][0]["x-module-intent"], "simulation")

        # Tombstone prevents zombie resurrection of pod-2 from stale peer rumor
        m1.merge_registry({}, incoming_tombstones={"pod-2": TombstoneRecord(deleted_at=now, heartbeat=4)})
        self.assertNotIn("pod-2", m1.registry)
        m1.merge_registry(
            {
                "pod-2": InstanceState(
                    base_url="http://pricing-simulator:8500",
                    instance_url="http://10.0.0.2:8500",
                    contract_id="pricing-simulator",
                    contract=c1,
                    heartbeat=3,
                    local_updated_at=now,
                )
            }
        )
        self.assertNotIn("pod-2", m1.registry)

    def test_load_tracker_and_prometheus_export(self):
        tracker = LoadTracker(window_sec=60.0)
        meta = InstanceLifecycleMeta(
            instance_id="pod-1",
            module_title="Catalog Indexer",
            module_slug="catalog-indexer",
            base_url="http://catalog-indexer:8500",
            bind_host="0.0.0.0",
            port=8500,
            active_tier="prod",
            manifest_path="/app/catalog.yaml",
            pid=123,
        )
        with tracker.track("catalog_read"):
            self.assertEqual(tracker.in_flight_total, 1)
        snap = tracker.snapshot(meta=meta, is_ready=True, is_draining=False, module_active_replicas=2)
        self.assertEqual(snap["in_flight_total"], 0)
        self.assertEqual(snap["requests_total"], 1)
        prom = tracker.to_prometheus(meta=meta, is_ready=True, is_draining=False, module_active_replicas=2)
        self.assertIn("mvp_requests_total", prom)


if __name__ == "__main__":
    unittest.main()
