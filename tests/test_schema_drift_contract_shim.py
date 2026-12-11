import contextlib
import io
import json
import os
import tempfile
import unittest
from schema_drift_contract_shim import SchemaDriftAnalyzer, SchemaDriftError
from schema_drift_contract_shim.cli import main


class TestSchemaDriftContractShim(unittest.TestCase):
    def test_snake_to_camel_coercion_and_default_injection(self):
        v1 = {
            "type": "object",
            "required": ["customer_id"],
            "properties": {
                "customer_id": {"type": "string"},
                "page_size": {"type": "string"},
                "tags": {"type": "string"},
                "old_opt": {"type": "string"},
            },
        }
        v2 = {
            "type": "object",
            "required": ["customerId", "tenant_tier"],
            "properties": {
                "customerId": {"type": "string"},
                "pageSize": {"type": "integer"},
                "tags": {"type": "array"},
                "tenant_tier": {"type": "string", "default": "pro"},
            },
        }
        shim = SchemaDriftAnalyzer().build_shim(v1, v2)
        self.assertTrue(shim.diff_report.compatible)
        res = shim.transform_request({
            "customer_id": "c-7",
            "page_size": "50",
            "tags": "priority",
            "old_opt": "drop-me",
        })
        self.assertEqual(res.payload, {
            "customerId": "c-7",
            "pageSize": 50,
            "tags": ["priority"],
            "tenant_tier": "pro",
        })
        self.assertEqual(res.dropped_fields, ["old_opt"])
        self.assertEqual(res.injected_defaults, ["tenant_tier"])
        codes = {w.code for w in res.warnings}
        self.assertIn("DEPRECATED_FIELD_NAME", codes)
        self.assertIn("TYPE_COERCED", codes)
        self.assertIn("REMOVED_FIELD_DROPPED", codes)

    def test_nested_path_migration_and_response_reverse_shim(self):
        v1 = {"type": "object", "properties": {"email": {"type": "string"}}}
        v2 = {"type": "object", "properties": {"user": {"type": "object", "properties": {"email": {"type": "string"}}}}}
        shim = SchemaDriftAnalyzer().build_shim(v1, v2)
        req = shim.transform_request({"email": "a@b.com"})
        self.assertEqual(req.payload, {"user": {"email": "a@b.com"}})
        resp = shim.transform_response({"user": {"email": "a@b.com"}})
        self.assertEqual(resp.payload, {"email": "a@b.com"})

    def test_breaking_unmapped_required_field_rejected(self):
        v1 = {"type": "object", "properties": {"a": {"type": "string"}}}
        v2 = {"type": "object", "required": ["a", "mandatory_token"], "properties": {"a": {"type": "string"}, "mandatory_token": {"type": "string"}}}
        shim = SchemaDriftAnalyzer().build_shim(v1, v2)
        self.assertFalse(shim.diff_report.compatible)
        self.assertEqual(shim.diff_report.unmapped_required_v2, ["mandatory_token"])
        with self.assertRaises(SchemaDriftError):
            shim.transform_request({"a": "ok"})

    def test_invalid_coercion_value_raises(self):
        v1 = {"type": "object", "properties": {"count": {"type": "string"}}}
        v2 = {"type": "object", "properties": {"count": {"type": "integer"}}}
        shim = SchemaDriftAnalyzer().build_shim(v1, v2)
        with self.assertRaises(SchemaDriftError):
            shim.transform_request({"count": "not-an-int"})

    def test_incompatible_type_change_flagged(self):
        v1 = {"type": "object", "properties": {"meta": {"type": "object", "properties": {"k": {"type": "string"}}}}}
        v2 = {"type": "object", "properties": {"meta": {"type": "boolean"}}}
        report = SchemaDriftAnalyzer().diff(v1, v2)
        self.assertIn("FIELD_REMOVED", {c.kind for c in report.changes})

    def test_cli_demo_and_file_mode(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main([])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["compatible"])
        self.assertEqual(out["adaptedPayload"]["maxResults"], 20)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump({
                "v1": {"type": "object", "properties": {"user_id": {"type": "string"}}},
                "v2": {"type": "object", "properties": {"userId": {"type": "string"}}},
                "payload": {"user_id": "u-1"},
            }, tmp)
            path = tmp.name
        try:
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = main(["--file", path])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["adaptedPayload"], {"userId": "u-1"})
        finally:
            os.remove(path)
