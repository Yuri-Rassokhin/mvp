import asyncio
import time
import unittest
from unittest.mock import MagicMock, patch

from mvp.autorouter import (
    _extract_public_paths_and_schemas,
    _state_allows_endpoint,
    build_coalesced_manager_openapi,
    build_deduplicated_integration_openapi,
)
from mvp.framework import _resolve_target, acall, call
from mvp.gossip import GossipMesh, InstanceState
from mvp.hooks import CloudNoOpHook


class TestMvpV021Visibility(unittest.TestCase):
    def _sample_contracts(self):
        pub_mod_mixed = {
            "openapi": "3.0.3",
            "info": {
                "title": "Order Validator",
                "x-contract-id": "order-validator",
                "x-module-slug": "order-validator",
                "x-mvp-visibility": "public",
            },
            "paths": {
                "/validate_orders": {
                    "post": {
                        "x-mvp-visibility": "public",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/PublicReq"}
                                }
                            }
                        },
                        "responses": {
                            "200": {
                                "description": "ok",
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/PublicResp"}
                                    }
                                },
                            }
                        },
                    }
                },
                "/internal_debug_dump": {
                    "post": {
                        "x-mvp-visibility": "private",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/PrivateSecretReq"}
                                }
                            }
                        },
                        "responses": {"200": {"description": "ok"}},
                    }
                },
            },
            "components": {
                "schemas": {
                    "PublicReq": {"type": "object", "properties": {"dbname": {"type": "string"}}},
                    "PublicResp": {
                        "type": "object",
                        "properties": {"nested": {"$ref": "#/components/schemas/PublicNested"}},
                    },
                    "PublicNested": {"type": "object", "properties": {"count": {"type": "integer"}}},
                    "PrivateSecretReq": {"type": "object", "properties": {"secret": {"type": "string"}}},
                }
            },
        }

        priv_mod = {
            "openapi": "3.0.3",
            "info": {
                "title": "Audit Ledger Engine",
                "x-contract-id": "audit-ledger",
                "x-module-slug": "audit-ledger",
                "x-mvp-visibility": "private",
            },
            "paths": {
                "/seal_audit_entry": {
                    "post": {
                        "x-mvp-visibility": "private",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/SealAuditInput"}
                                }
                            }
                        },
                        "responses": {"200": {"description": "ok"}},
                    }
                },
                "/verify_audit_entry": {
                    "post": {
                        "x-mvp-visibility": "private",
                        "responses": {"200": {"description": "ok"}},
                    }
                },
            },
            "components": {
                "schemas": {
                    "SealAuditInput": {"type": "object", "properties": {"consumer_id": {"type": "string"}}}
                }
            },
        }
        return pub_mod_mixed, priv_mod

    def test_private_module_and_endpoint_excluded_from_external_integration_and_ui_openapi(self):
        pub_mod_mixed, priv_mod = self._sample_contracts()
        now = time.time()

        mesh = GossipMesh("jobs-1", "http://order-validator:8500", "http://10.244.0.10:8500", "order-validator")
        mesh._update_self_state(pub_mod_mixed, active_requests=1)
        mesh.merge_registry(
            {
                "proof-1": InstanceState(
                    base_url="http://audit-ledger:8500",
                    instance_url="http://10.244.0.21:8500",
                    contract_id="audit-ledger",
                    contract=priv_mod,
                    heartbeat=2,
                    local_updated_at=now,
                    active_requests=3,
                ),
                "proof-2": InstanceState(
                    base_url="http://audit-ledger:8500",
                    instance_url="http://10.244.0.22:8500",
                    contract_id="audit-ledger",
                    contract=priv_mod,
                    heartbeat=2,
                    local_updated_at=now,
                    active_requests=0,
                ),
            }
        )

        # 1. Внешний OpenAPI 3.0.3 (/integration): ни приватного модуля, ни приватного эндпоинта, ни их схем
        integ = build_deduplicated_integration_openapi(
            registry=mesh.registry,
            gateway_server_url="https://api.example.com",
            orchestrator_hook=CloudNoOpHook(),
        )
        self.assertEqual([t["x-contract-id"] for t in integ["tags"]], ["order-validator"])
        self.assertNotIn("x-mvp-visibility", integ["tags"][0])
        self.assertEqual(list(integ["paths"].keys()), ["/validate_orders"])
        self.assertNotIn("x-mvp-visibility", integ["paths"]["/validate_orders"]["post"])
        self.assertIn("PublicReq", integ["components"]["schemas"])
        self.assertIn("PublicResp", integ["components"]["schemas"])
        self.assertIn("PublicNested", integ["components"]["schemas"])
        self.assertNotIn("PrivateSecretReq", integ["components"]["schemas"])
        self.assertNotIn("SealAuditInput", integ["components"]["schemas"])

        # 2. Публичный менеджерский /openapi (для Studio UI): приватный модуль полностью скрыт
        ui_openapi = build_coalesced_manager_openapi(
            registry=mesh.registry,
            local_instance_id="jobs-1",
            local_inflight=1,
            include_private=False,
        )
        self.assertEqual([m["contract_id"] for m in ui_openapi["modules"]], ["order-validator"])
        self.assertEqual(list(ui_openapi["modules"][0]["endpoints"].keys()), ["/validate_orders"])
        self.assertNotIn("PrivateSecretReq", ui_openapi["components"]["schemas"])
        self.assertNotIn("SealAuditInput", ui_openapi["components"]["schemas"])

        # 3. Внутренний mesh /openapi?include_private=true: приватный модуль виден со всеми репликами
        mesh_openapi = build_coalesced_manager_openapi(
            registry=mesh.registry,
            local_instance_id="jobs-1",
            local_inflight=1,
            include_private=True,
        )
        by_id = {m["contract_id"]: m for m in mesh_openapi["modules"]}
        self.assertIn("audit-ledger", by_id)
        self.assertEqual(by_id["audit-ledger"]["visibility"], "private")
        self.assertEqual(by_id["audit-ledger"]["replica_count"], 2)
        self.assertIn("/seal_audit_entry", by_id["audit-ledger"]["endpoints"])
        self.assertIn("SealAuditInput", mesh_openapi["components"]["schemas"])

        # 4. Балансировка _resolve_target выбирает наименее загруженную реплику приватного модуля (proof-2, load=0)
        chosen = _resolve_target(mesh_openapi["modules"], module="audit-ledger")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["instance_id"], "proof-2")
        self.assertEqual(chosen["base_url"], "http://10.244.0.22:8500")

        # 5. Глобальный прокси блокирует вызов приватного модуля снаружи и разрешает внутри mesh
        priv_state = mesh.registry["proof-1"]
        pub_state = mesh.registry["jobs-1"]
        self.assertFalse(_state_allows_endpoint(priv_state, "seal_audit_entry", allow_private=False))
        self.assertTrue(_state_allows_endpoint(priv_state, "seal_audit_entry", allow_private=True))
        self.assertFalse(_state_allows_endpoint(pub_state, "internal_debug_dump", allow_private=False))
        self.assertTrue(_state_allows_endpoint(pub_state, "internal_debug_dump", allow_private=True))
        self.assertTrue(_state_allows_endpoint(pub_state, "validate_orders", allow_private=False))

    def test_sync_call_inside_running_event_loop_and_async_acall(self):
        _, priv_mod = self._sample_contracts()
        mesh_doc = {
            "title": "MVP Framework Manager",
            "modules": [
                {
                    "instance_id": "audit-ledger",
                    "contract_id": "audit-ledger",
                    "module_slug": "audit-ledger",
                    "visibility": "private",
                    "title": "Audit Ledger Engine",
                    "base_url": "http://audit-ledger:8500",
                    "replica_count": 1,
                    "active_requests": 0,
                    "instances": [
                        {
                            "instance_id": "proof-pod-1",
                            "instance_url": "http://10.244.0.55:8500",
                            "base_url": "http://audit-ledger:8500",
                            "active_requests": 0,
                        }
                    ],
                    "endpoints": priv_mod["paths"],
                }
            ],
            "components": priv_mod["components"],
        }

        async def fake_fetch(include_private: bool = False):
            self.assertTrue(include_private)
            return "http://catalog-indexer:8500", mesh_doc

        mock_resp = MagicMock()
        mock_resp.headers = {}
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"sealed": True, "sha256": "abc123"}

        async def run_both_from_async_loop():
            with patch("mvp.framework.fetch_global_contract", side_effect=fake_fetch):
                with patch("mvp.framework.requests.post", return_value=mock_resp) as post_mock:
                    sync_res = call(endpoint="seal_audit_entry", module="audit-ledger", data={"x": 1})
                    self.assertEqual(sync_res["sealed"], True)
                    called_url = post_mock.call_args[0][0]
                    self.assertEqual(called_url, "http://10.244.0.55:8500/seal_audit_entry")
                    self.assertEqual(post_mock.call_args[1]["headers"]["X-Mesh-Version"], "1.0")

                class FakeAsyncClient:
                    def __init__(self, *args, **kwargs):
                        pass

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                    async def post(self, url, json=None, headers=None):
                        assert url == "http://10.244.0.55:8500/seal_audit_entry"
                        assert headers.get("X-Mesh-Version") == "1.0"
                        return mock_resp

                with patch("mvp.framework.httpx.AsyncClient", FakeAsyncClient):
                    async_res = await acall(endpoint="seal_audit_entry", module="audit-ledger", data={"x": 2})
                    self.assertEqual(async_res["sha256"], "abc123")

        asyncio.run(run_both_from_async_loop())


if __name__ == "__main__":
    unittest.main()
