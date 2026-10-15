"""Admission composition preserves evidence and canonical signing bytes."""
import unittest
from tools.application_release import canonical, compose


class ApplicationReleaseTests(unittest.TestCase):
    def metadata(self):
        return {
            "schema": "makersbrain.odoo.extension-release.v2",
            "source": {"commit": "a" * 40},
            "odoo_runtime": {"evidence": "observed-runtime"},
            "extension_bundle": {"evidence": "observed-extension"},
            "pair_qualifications": [{"qualified": "exact-pair"}],
            "addons": {"mb_control": "19.0.1.0.0"},
            "locked_dependencies": [{"name": "observed-dependency"}],
            "bridge_contract_digest": "sha256:" + "b" * 64,
        }

    def compose(self, metadata=None, **kwargs):
        inputs = dict(release_id="odoo-2026.09.14-abcdef1234567890", built_at="2026-09-14T12:00:00Z", capability_registry_version=1, schema_epoch=1, upgradeable_from=[])
        inputs.update(kwargs)
        return compose(self.metadata() if metadata is None else metadata, **inputs)

    def test_evidence_is_preserved_and_signature_is_added_only_after_signing(self):
        metadata = self.metadata()
        result = self.compose(metadata)
        for key in ("odoo_runtime", "extension_bundle", "pair_qualifications", "addons", "locked_dependencies", "bridge_contract_digest"):
            self.assertEqual(result[key], metadata[key])
        self.assertNotIn("admission_signature", result)
        self.assertEqual(result["source_commit"], metadata["source"]["commit"])
        self.assertEqual(result["schema_version"], 2)
        self.assertEqual(result["change_class"], "C")

    def test_upgrade_sources_have_conservative_compatibility_and_stable_order(self):
        result = self.compose(upgradeable_from=["older-b", "older-a", "older-b"])
        self.assertEqual(result["upgradeable_from"], ["older-a", "older-b"])
        self.assertEqual(result["database_runtime_compatibility"], {"older-a": "none", "older-b": "none"})
        with self.assertRaises(ValueError):
            self.compose(upgradeable_from=["odoo-2026.09.14-abcdef1234567890"])

    def test_invalid_release_admission_inputs_are_rejected(self):
        for changed in ({"release_id": "unqualified"}, {"built_at": "2026-09-14T12:00:00"}, {"capability_registry_version": 0}, {"schema_epoch": 0}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.compose(**changed)
        invalid = self.metadata()
        invalid["schema"] = "makersbrain.odoo.release.v1"
        with self.assertRaises(ValueError):
            self.compose(invalid)
        invalid = self.metadata()
        invalid["source"]["commit"] = "short-sha"
        with self.assertRaises(ValueError):
            self.compose(invalid)

    def test_signing_canonicalization_uses_utf16_key_order_and_literal_unicode(self):
        self.assertEqual(canonical({"\ue000": 1, "\U00010000": 2, "a": "é"}), '{"a":"é","𐀀":2,"":1}')
        self.assertEqual(canonical({"z": [True, None, 2], "a": "line\nquote\""}), '{"a":"line\\nquote\\\"","z":[true,null,2]}')
        with self.assertRaises(ValueError):
            canonical({"unsupported": 1.5})


if __name__ == "__main__":
    unittest.main()
