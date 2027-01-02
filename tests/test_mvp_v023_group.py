import tempfile
import time
import unittest
from pathlib import Path

import yaml

from mvp.autorouter import (
    _extract_manifest_group,
    build_coalesced_manager_openapi,
    build_deduplicated_integration_openapi,
)
from mvp.gossip import GossipMesh, InstanceState
from mvp.hooks import CloudNoOpHook


class TestMvpV023ModuleGroup(unittest.TestCase):
    def test_extract_manifest_group_optional_string(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            grouped_path = Path(tmpdir) / "grouped.yaml"
            grouped_path.write_text(
                "name: Billing Engine\ngroup: Commerce\nendpoints:\n  compute_invoice:\n    visibility: public\n",
                encoding="utf-8",
            )
            ungrouped_path = Path(tmpdir) / "ungrouped.yaml"
            ungrouped_path.write_text(
                "name: Auth Service\nendpoints:\n  verify_token:\n    visibility: public\n",
                encoding="utf-8",
            )
            grouped_manifest = yaml.safe_load(grouped_path.read_text(encoding="utf-8"))
            ungrouped_manifest = yaml.safe_load(ungrouped_path.read_text(encoding="utf-8"))

        self.assertEqual(_extract_manifest_group(grouped_manifest), "Commerce")
        self.assertIsNone(_extract_manifest_group(ungrouped_manifest))
        self.assertIsNone(_extract_manifest_group({"name": "Blank Group", "group": "   "}))
        self.assertEqual(
            _extract_manifest_group({"name": "Extension Group", "x-module-group": "Logistics"}),
            "Logistics",
        )

    def test_group_propagates_across_network_openapi_and_integration_contracts(self):
        now = time.time()
        commerce_contract = {
            "openapi": "3.0.3",
            "info": {
                "title": "Billing Engine",
                "description": "Calculates recurring invoices",
                "x-contract-id": "billing-engine",
                "x-module-slug": "billing-engine",
                "x-mvp-visibility": "public",
                "x-module-group": "Commerce",
            },
            "paths": {
                "/compute_invoice": {
                    "post": {
                        "x-mvp-visibility": "public",
                        "responses": {"200": {"description": "ok"}},
                    }
                }
            },
            "components": {"schemas": {}},
        }
        ungrouped_contract = {
            "openapi": "3.0.3",
            "info": {
                "title": "Auth Service",
                "description": "Validates bearer tokens",
                "x-contract-id": "auth-service",
                "x-module-slug": "auth-service",
                "x-mvp-visibility": "public",
            },
            "paths": {
                "/verify_token": {
                    "post": {
                        "x-mvp-visibility": "public",
                        "responses": {"200": {"description": "ok"}},
                    }
                }
            },
            "components": {"schemas": {}},
        }

        mesh = GossipMesh(
            "billing-1",
            "http://billing-engine:8500",
            "http://10.244.0.11:8500",
            "billing-engine",
        )
        mesh._update_self_state(commerce_contract, active_requests=0)
        mesh.merge_registry(
            {
                "auth-1": InstanceState(
                    base_url="http://auth-service:8500",
                    instance_url="http://10.244.0.12:8500",
                    contract_id="auth-service",
                    contract=ungrouped_contract,
                    heartbeat=1,
                    local_updated_at=now,
                    active_requests=0,
                )
            }
        )

        # 1. Strict OpenAPI 3.0.3 network specification (/integration)
        integ = build_deduplicated_integration_openapi(
            registry=mesh.registry,
            gateway_server_url="https://mesh.example.com",
            orchestrator_hook=CloudNoOpHook(),
        )
        tags_by_id = {t["x-contract-id"]: t for t in integ["tags"]}
        self.assertEqual(tags_by_id["billing-engine"]["x-module-group"], "Commerce")
        self.assertNotIn("x-module-group", tags_by_id["auth-service"])
        self.assertEqual(
            integ["paths"]["/compute_invoice"]["post"]["x-mvp-module-group"],
            "Commerce",
        )
        self.assertNotIn(
            "x-mvp-module-group",
            integ["paths"]["/verify_token"]["post"],
        )

        # 2. Coalesced manager OpenAPI contract (/openapi)
        coalesced = build_coalesced_manager_openapi(mesh.registry)
        mods_by_id = {m["contract_id"]: m for m in coalesced["modules"]}
        self.assertEqual(mods_by_id["billing-engine"]["group"], "Commerce")
        self.assertEqual(mods_by_id["billing-engine"]["x-module-group"], "Commerce")
        self.assertEqual(
            mods_by_id["billing-engine"]["openapi_extensions"]["x-module-group"],
            "Commerce",
        )
        self.assertIsNone(mods_by_id["auth-service"]["group"])
        self.assertNotIn("x-module-group", mods_by_id["auth-service"])


if __name__ == "__main__":
    unittest.main()
