"""JSON Schema drift analyzer, field-mapping synthesizer, and runtime payload shim."""
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


class SchemaDriftError(ValueError):
    """Raised when a payload cannot be safely adapted to the evolved schema."""


def _normalize_identifier(name: str) -> str:
    # Convert camelCase / PascalCase / kebab-case / snake_case into canonical lowercase token
    s1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return re.sub(r"[-_\s]+", "", s1).lower()


def _tokenize_identifier(name: str) -> Set[str]:
    s1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return {tok for tok in re.split(r"[-_\s.]+", s1.lower()) if tok}


def _flatten_schema(schema: Dict[str, Any], prefix: str = "") -> Dict[str, Tuple[Dict[str, Any], bool]]:
    """Returns {dotted_path: (field_schema, is_required)} for object properties."""
    props = schema.get("properties")
    if not isinstance(props, dict):
        return {}
    required_set = set(schema.get("required", []))
    out: Dict[str, Tuple[Dict[str, Any], bool]] = {}
    for k, v in props.items():
        if not isinstance(v, dict):
            continue
        path = f"{prefix}.{k}" if prefix else k
        if v.get("type") == "object" and isinstance(v.get("properties"), dict):
            out.update(_flatten_schema(v, path))
        else:
            out[path] = (v, k in required_set)
    return out


def _get_nested(obj: Dict[str, Any], path: str) -> Tuple[bool, Any]:
    curr: Any = obj
    for part in path.split("."):
        if not isinstance(curr, dict) or part not in curr:
            return False, None
        curr = curr[part]
    return True, curr


def _set_nested(obj: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    curr = obj
    for part in parts[:-1]:
        nxt = curr.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            curr[part] = nxt
        curr = nxt
    curr[parts[-1]] = value


@dataclass(frozen=True)
class CoercionRule:
    source_type: str
    target_type: str
    kind: str  # "identity" | "str_to_int" | "int_to_str" | "str_to_float" | "str_to_bool" | "scalar_to_array" | "array_to_scalar"


@dataclass(frozen=True)
class FieldMapping:
    source_path: str
    target_path: str
    coercion: CoercionRule
    confidence: float
    reason: str


@dataclass(frozen=True)
class DeprecationNotice:
    code: str
    field: str
    replacement: Optional[str]
    message: str


@dataclass(frozen=True)
class SchemaChange:
    kind: str
    field_path: str
    breaking: bool
    detail: str


@dataclass
class SchemaDiffReport:
    compatible: bool
    compatibility_score: float
    mappings: List[FieldMapping] = field(default_factory=list)
    changes: List[SchemaChange] = field(default_factory=list)
    defaults_injected: Dict[str, Any] = field(default_factory=dict)
    unmapped_required_v2: List[str] = field(default_factory=list)


@dataclass
class AdaptedPayload:
    payload: Dict[str, Any]
    warnings: List[DeprecationNotice] = field(default_factory=list)
    dropped_fields: List[str] = field(default_factory=list)
    injected_defaults: List[str] = field(default_factory=list)


def _infer_coercion(src_type: str, dst_type: str) -> Optional[CoercionRule]:
    if src_type == dst_type or not src_type or not dst_type:
        return CoercionRule(src_type or "any", dst_type or "any", "identity")
    pair = (src_type, dst_type)
    mapping = {
        ("string", "integer"): "str_to_int",
        ("string", "number"): "str_to_float",
        ("integer", "number"): "identity",
        ("integer", "string"): "int_to_str",
        ("number", "string"): "int_to_str",
        ("string", "boolean"): "str_to_bool",
        ("boolean", "string"): "int_to_str",
        ("string", "array"): "scalar_to_array",
        ("integer", "array"): "scalar_to_array",
        ("array", "string"): "array_to_scalar",
    }
    kind = mapping.get(pair)
    if kind is None:
        return None
    return CoercionRule(src_type, dst_type, kind)


def _apply_coercion(value: Any, rule: CoercionRule, field_name: str) -> Any:
    k = rule.kind
    if k == "identity" or value is None:
        return value
    if k == "str_to_int":
        if isinstance(value, bool):
            raise SchemaDriftError(f"Cannot coerce boolean to integer for '{field_name}'")
        if isinstance(value, int):
            return value
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            return int(value.strip())
        raise SchemaDriftError(f"Cannot safely coerce '{value}' to integer for '{field_name}'")
    if k == "str_to_float":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError as exc:
                raise SchemaDriftError(f"Cannot coerce '{value}' to number for '{field_name}'") from exc
        raise SchemaDriftError(f"Cannot coerce {type(value).__name__} to number for '{field_name}'")
    if k == "int_to_str":
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)
    if k == "str_to_bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes"):
                return True
            if low in ("false", "0", "no"):
                return False
        raise SchemaDriftError(f"Cannot coerce '{value}' to boolean for '{field_name}'")
    if k == "scalar_to_array":
        return value if isinstance(value, list) else [value]
    if k == "array_to_scalar":
        if isinstance(value, list) and len(value) == 1:
            return str(value[0])
        raise SchemaDriftError(f"Cannot coerce multi-element array to scalar for '{field_name}'")
    return value


class ContractShim:
    """Runnable request/response adapter generated from v1 -> v2 schema drift analysis."""

    def __init__(self, diff_report: SchemaDiffReport, v2_types: Dict[str, str]) -> None:
        self.diff_report = diff_report
        self._v2_types = v2_types
        self._forward_map: Dict[str, FieldMapping] = {m.source_path: m for m in diff_report.mappings}
        self._reverse_map: Dict[str, FieldMapping] = {m.target_path: m for m in diff_report.mappings}

    def transform_request(self, v1_payload: Dict[str, Any], strict: bool = True) -> AdaptedPayload:
        if strict and self.diff_report.unmapped_required_v2:
            missing = ", ".join(self.diff_report.unmapped_required_v2)
            raise SchemaDriftError(f"Upstream v2 requires unmapped fields without defaults: {missing}")

        out: Dict[str, Any] = {}
        warnings: List[DeprecationNotice] = []
        dropped: List[str] = []
        injected: List[str] = []

        # Map known v1 fields to v2 positions
        for src_path, mapping in self._forward_map.items():
            present, val = _get_nested(v1_payload, src_path)
            if not present:
                continue
            coerced = _apply_coercion(val, mapping.coercion, mapping.target_path)
            _set_nested(out, mapping.target_path, coerced)
            if src_path != mapping.target_path:
                warnings.append(
                    DeprecationNotice(
                        code="DEPRECATED_FIELD_NAME",
                        field=src_path,
                        replacement=mapping.target_path,
                        message=f"Field '{src_path}' renamed/moved to '{mapping.target_path}' ({mapping.reason})",
                    )
                )
            if mapping.coercion.kind != "identity":
                warnings.append(
                    DeprecationNotice(
                        code="TYPE_COERCED",
                        field=mapping.target_path,
                        replacement=None,
                        message=f"Coerced '{src_path}' from {mapping.coercion.source_type} to {mapping.coercion.target_type}",
                    )
                )

        # Track dropped top-level keys not mapped anywhere
        mapped_roots = {p.split(".", 1)[0] for p in self._forward_map}
        for key in v1_payload:
            if key not in mapped_roots:
                dropped.append(key)
                warnings.append(
                    DeprecationNotice(
                        code="REMOVED_FIELD_DROPPED",
                        field=key,
                        replacement=None,
                        message=f"Legacy field '{key}' is absent in v2 schema and was dropped",
                    )
                )

        # Inject defaults for newly introduced v2 fields
        for dst_path, default_val in self.diff_report.defaults_injected.items():
            present, _ = _get_nested(out, dst_path)
            if not present:
                _set_nested(out, dst_path, default_val)
                injected.append(dst_path)

        return AdaptedPayload(
            payload=out,
            warnings=warnings,
            dropped_fields=dropped,
            injected_defaults=injected,
        )

    def transform_response(self, v2_payload: Dict[str, Any]) -> AdaptedPayload:
        """Maps an upstream v2 response back into the legacy v1 consumer contract."""
        out: Dict[str, Any] = {}
        warnings: List[DeprecationNotice] = []
        for dst_path, mapping in self._reverse_map.items():
            present, val = _get_nested(v2_payload, dst_path)
            if not present:
                continue
            rev_rule = _infer_coercion(mapping.coercion.target_type, mapping.coercion.source_type)
            converted = _apply_coercion(val, rev_rule, mapping.source_path) if rev_rule else val
            _set_nested(out, mapping.source_path, converted)
            if dst_path != mapping.source_path:
                warnings.append(
                    DeprecationNotice(
                        code="RESPONSE_FIELD_SHIMMED",
                        field=dst_path,
                        replacement=mapping.source_path,
                        message=f"Mapped v2 response field '{dst_path}' back to v1 '{mapping.source_path}'",
                    )
                )
        return AdaptedPayload(payload=out, warnings=warnings)


class SchemaDriftAnalyzer:
    """Analyzes JSON Schema evolution and synthesizes backward-compatible ContractShims."""

    def __init__(self, similarity_threshold: float = 0.72) -> None:
        self.similarity_threshold = similarity_threshold

    def diff(self, v1_schema: Dict[str, Any], v2_schema: Dict[str, Any]) -> SchemaDiffReport:
        v1_flat = _flatten_schema(v1_schema)
        v2_flat = _flatten_schema(v2_schema)

        mappings: List[FieldMapping] = []
        changes: List[SchemaChange] = []
        matched_v1: Set[str] = set()
        matched_v2: Set[str] = set()

        # Pass 1: exact path matches
        for path in sorted(set(v1_flat) & set(v2_flat)):
            s1, _ = v1_flat[path]
            s2, _ = v2_flat[path]
            coercion = _infer_coercion(str(s1.get("type", "")), str(s2.get("type", "")))
            if coercion is None:
                changes.append(SchemaChange("INCOMPATIBLE_TYPE", path, True, f"{s1.get('type')} -> {s2.get('type')}"))
                continue
            matched_v1.add(path)
            matched_v2.add(path)
            if coercion.kind != "identity":
                changes.append(SchemaChange("TYPE_COERCION", path, False, f"{s1.get('type')} -> {s2.get('type')}"))
            mappings.append(FieldMapping(path, path, coercion, 1.0, "exact path match"))

        # Pass 2: normalized snake/camel or leaf-path moves
        rem_v1 = [p for p in sorted(v1_flat) if p not in matched_v1]
        rem_v2 = [p for p in sorted(v2_flat) if p not in matched_v2]

        for p1 in list(rem_v1):
            s1, _ = v1_flat[p1]
            leaf1 = p1.split(".")[-1]
            norm1 = _normalize_identifier(leaf1)
            best: Optional[Tuple[float, str, CoercionRule, str]] = None

            for p2 in rem_v2:
                if p2 in matched_v2:
                    continue
                s2, _ = v2_flat[p2]
                coercion = _infer_coercion(str(s1.get("type", "")), str(s2.get("type", "")))
                if coercion is None:
                    continue
                leaf2 = p2.split(".")[-1]
                norm2 = _normalize_identifier(leaf2)
                if norm1 == norm2:
                    score = 0.98
                    reason = "canonical case/path equivalence"
                else:
                    seq = SequenceMatcher(None, norm1, norm2).ratio()
                    t1, t2 = _tokenize_identifier(leaf1), _tokenize_identifier(leaf2)
                    jaccard = len(t1 & t2) / max(1, len(t1 | t2))
                    score = max(seq, jaccard)
                    reason = f"fuzzy identifier similarity ({score:.2f})"
                if score >= self.similarity_threshold and (best is None or score > best[0]):
                    best = (score, p2, coercion, reason)

            if best is not None:
                score, p2, coercion, reason = best
                matched_v1.add(p1)
                matched_v2.add(p2)
                mappings.append(FieldMapping(p1, p2, coercion, round(score, 3), reason))
                changes.append(SchemaChange("FIELD_RENAMED_OR_MOVED", f"{p1} -> {p2}", False, reason))

        # Pass 3: removed v1 fields and newly added v2 fields
        for p1 in sorted(set(v1_flat) - matched_v1):
            changes.append(SchemaChange("FIELD_REMOVED", p1, False, "Field removed in v2; dropped by shim"))

        defaults_injected: Dict[str, Any] = {}
        unmapped_req_v2: List[str] = []
        for p2 in sorted(set(v2_flat) - matched_v2):
            s2, req2 = v2_flat[p2]
            if "default" in s2:
                defaults_injected[p2] = s2["default"]
                changes.append(SchemaChange("NEW_FIELD_WITH_DEFAULT", p2, False, f"Default={s2['default']!r}"))
            elif req2:
                unmapped_req_v2.append(p2)
                changes.append(SchemaChange("BREAKING_NEW_REQUIRED", p2, True, "New required field has no default"))
            else:
                changes.append(SchemaChange("NEW_OPTIONAL_FIELD", p2, False, "Optional in v2"))

        total_fields = max(1, len(v1_flat) + len(unmapped_req_v2))
        compat_score = round(max(0.0, 1.0 - (len(unmapped_req_v2) + sum(1 for c in changes if c.kind == "INCOMPATIBLE_TYPE")) / total_fields), 3)
        compatible = not any(c.breaking for c in changes)

        return SchemaDiffReport(
            compatible=compatible,
            compatibility_score=compat_score,
            mappings=mappings,
            changes=changes,
            defaults_injected=defaults_injected,
            unmapped_required_v2=unmapped_req_v2,
        )

    def build_shim(self, v1_schema: Dict[str, Any], v2_schema: Dict[str, Any]) -> ContractShim:
        report = self.diff(v1_schema, v2_schema)
        v2_flat = _flatten_schema(v2_schema)
        v2_types = {p: str(s.get("type", "any")) for p, (s, _) in v2_flat.items()}
        return ContractShim(report, v2_types)
