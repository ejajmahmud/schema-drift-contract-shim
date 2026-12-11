"""CLI for Schema Drift Contract Shim."""
import argparse
import json
from typing import List, Optional
from .core import SchemaDriftAnalyzer

_DEMO_V1 = {
    "type": "object",
    "required": ["user_id", "max_results"],
    "properties": {
        "user_id": {"type": "string"},
        "max_results": {"type": "string"},
        "legacy_flag": {"type": "boolean"},
    },
}
_DEMO_V2 = {
    "type": "object",
    "required": ["userId", "maxResults", "api_version"],
    "properties": {
        "userId": {"type": "string"},
        "maxResults": {"type": "integer"},
        "api_version": {"type": "string", "default": "2026-12"},
    },
}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Diff evolved tool schemas and run backward-compatible shims")
    parser.add_argument("--file", help="JSON file with {'v1': ..., 'v2': ..., 'payload': ...}")
    args = parser.parse_args(argv)

    if args.file:
        with open(args.file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        v1, v2, payload = data["v1"], data["v2"], data["payload"]
    else:
        v1, v2 = _DEMO_V1, _DEMO_V2
        payload = {"user_id": "usr-42", "max_results": "20", "legacy_flag": True}

    analyzer = SchemaDriftAnalyzer()
    shim = analyzer.build_shim(v1, v2)
    adapted = shim.transform_request(payload, strict=False)
    print(json.dumps({
        "compatible": shim.diff_report.compatible,
        "compatibilityScore": shim.diff_report.compatibility_score,
        "adaptedPayload": adapted.payload,
        "droppedFields": adapted.dropped_fields,
        "injectedDefaults": adapted.injected_defaults,
        "warnings": [
            {"code": w.code, "field": w.field, "replacement": w.replacement, "message": w.message}
            for w in adapted.warnings
        ],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
