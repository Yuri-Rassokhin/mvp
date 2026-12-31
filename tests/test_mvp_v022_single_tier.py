import tempfile
from pathlib import Path
import unittest

from mvp.autorouter import _resolve_effective_request_tier, get_repo_root


class TestMvpV022SingleTierAndNoMock(unittest.TestCase):
    def test_single_tier_disables_dev_and_mock_requests(self):
        # Default request without X-MVP-Tier header resolves strictly to prod
        tier, err = _resolve_effective_request_tier(
            None,
            "prod",
            single_tier=True,
            disable_mock=True,
        )
        self.assertEqual(tier, "prod")
        self.assertIsNone(err)

        # Even if state_box somehow held 'mock', disable_mock pins default to 'prod'
        tier2, err2 = _resolve_effective_request_tier(
            "",
            "mock",
            single_tier=True,
            disable_mock=True,
        )
        self.assertEqual(tier2, "prod")
        self.assertIsNone(err2)

        # Explicit X-MVP-Tier: dev is rejected
        t_dev, e_dev = _resolve_effective_request_tier(
            "dev",
            "prod",
            single_tier=True,
            disable_mock=True,
        )
        self.assertIsNone(t_dev)
        self.assertIn("dev", e_dev)

        # Explicit X-MVP-Tier: mock is rejected
        t_mock, e_mock = _resolve_effective_request_tier(
            "mock",
            "prod",
            single_tier=True,
            disable_mock=True,
        )
        self.assertIsNone(t_mock)
        self.assertIn("mock", e_mock)

        # Unknown X-MVP-Tier header is rejected instead of falling back to mock
        t_unk, e_unk = _resolve_effective_request_tier(
            "preprod",
            "prod",
            single_tier=True,
            disable_mock=True,
        )
        self.assertIsNone(t_unk)
        self.assertIsNotNone(e_unk)

    def test_legacy_multi_tier_mode_preserved_when_flags_false(self):
        t_dev, e_dev = _resolve_effective_request_tier(
            "dev",
            "prod",
            single_tier=False,
            disable_mock=False,
        )
        self.assertEqual(t_dev, "dev")
        self.assertIsNone(e_dev)

        t_mock, e_mock = _resolve_effective_request_tier(
            "mock",
            "prod",
            single_tier=False,
            disable_mock=False,
        )
        self.assertEqual(t_mock, "mock")
        self.assertIsNone(e_mock)

    def test_get_repo_root_recognizes_backend_bytecode_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            manifest = app_root / "backend" / "services" / "fulfillment" / "order_routing" / "mvp.yaml"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("name: Order Routing\nendpoints: {}\n", encoding="utf-8")
            (app_root / "backend" / "config.pyc").write_bytes(b"pyc")
            self.assertEqual(get_repo_root(manifest), app_root.resolve())


if __name__ == "__main__":
    unittest.main()
