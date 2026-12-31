"""Stdlib-only drift-prevention and behavioral tests for schemas/*.schema.json.

Keywords verified by this stdlib Draft-07 subset validator (editor runtimes
implement the full Draft-07 specification independently):
    type, const, enum, required, additionalProperties, properties, items,
    uniqueItems, minLength, minItems, maxItems, pattern, not, allOf,
    if/then/else.

Whole-value / trailing-anchor regex patterns use an explicit ``\\Z`` adapter
(replacing an unescaped final ``$`` with ``\\Z`` before ``re.search``) so
trailing newline vectors are rejected just as they are in ECMA-262.
"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from ft3_tools.catalog import (
    CatalogError,
    FORMULA_PREFIXES,
    REFERENCE_KEYS,
    REGISTRY_KEYS,
    RENUMBERED_KEYS,
    RETIRED_KEYS,
    StrictLoader,
    TACTIC_FIELDS,
    TECHNIQUE_JSON_FIELDS,
    _reject_duplicate_json_keys,
    _reject_json_constant,
    load_base_snapshot,
    load_catalog,
)
from tests.helpers import ROOT
from tests.test_catalog import (
    SAMPLE_UUID_1,
    SAMPLE_UUID_2,
    _commit_all,
    _init_git_repo,
    canonical_json,
    make_technique,
)

SCHEMAS_DIR = ROOT / "schemas"
DRAFT07_URI = "http://json-schema.org/draft-07/schema#"
EXPECTED_SCHEMA_FILES = {
    "tactic.schema.json",
    "technique.schema.json",
    "order.schema.json",
    "reference-exceptions.schema.json",
    "retired-uuids.schema.json",
}
ASCII_WS_CHARS = (" ", "\t", "\n", "\r", "\f", "\v")
NON_ASCII_WS_EDGE_CHARS = ("\x1c", "\x1d", "\x1e", "\x1f", "\u0085", "\ufeff")
REASON_FORBIDDEN_CHARS = ("\r", "\n", "\x00", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\u0085", "\u2028", "\u2029")


def _load_schema_bytes(raw: bytes, source: str) -> dict[str, Any]:
    if raw.startswith(b"\xef\xbb\xbf"):
        raise CatalogError(f"{source}: UTF-8 BOM is not allowed")
    if b"\r" in raw:
        raise CatalogError(f"{source}: CR/CRLF is not allowed")
    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except CatalogError:
        raise
    except (ValueError, RecursionError) as exc:
        raise CatalogError(f"{source}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CatalogError(f"{source}: schema root must be an object")
    return data


def _load_schema(name: str) -> dict[str, Any]:
    path = SCHEMAS_DIR / name
    return _load_schema_bytes(path.read_bytes(), str(path))


def _adapt_pattern(pattern: str) -> str:
    """Replace an unescaped trailing '$' with '\\Z' for ECMA-262 newline parity."""
    if not pattern.endswith("$"):
        return pattern
    backslashes = 0
    idx = len(pattern) - 2
    while idx >= 0 and pattern[idx] == "\\":
        backslashes += 1
        idx -= 1
    if backslashes % 2 == 0:
        return pattern[:-1] + r"\Z"
    return pattern


SUPPORTED_KEYWORDS = frozenset({
    "$schema", "title", "type", "const", "enum", "required",
    "additionalProperties", "properties", "items", "uniqueItems",
    "minLength", "minItems", "maxItems", "pattern", "not", "allOf",
    "if", "then", "else",
})


def _expected_formula_pattern() -> str:
    escaped = "".join(r"\t" if c == "\t" else r"\n" if c == "\n" else r"\r" if c == "\r" else r"\-" if c == "-" else c for c in FORMULA_PREFIXES)
    return f"^[{escaped}]"


def _normalize_json(value: Any) -> Any:
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        return ("num", int(value) if isinstance(value, float) and value.is_integer() else value)
    if isinstance(value, list):
        return ("list", [_normalize_json(item) for item in value])
    if isinstance(value, dict):
        return ("dict", {k: _normalize_json(v) for k, v in sorted(value.items())})
    return ("scalar", value)


def _json_key(value: Any) -> str:
    return json.dumps(_normalize_json(value), sort_keys=True, ensure_ascii=True)


def _same_json_scalar(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    return left == right


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer()
        )
    if expected == "boolean":
        return isinstance(value, bool)
    raise AssertionError(f"unsupported schema type: {expected!r}")


def _validate(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    unknown = set(schema) - SUPPORTED_KEYWORDS
    if unknown:
        raise AssertionError(f"{path}: unsupported schema keyword(s): {sorted(unknown)}")
    errors: list[str] = []
    if "type" in schema and not _matches_type(value, schema["type"]):
        return [f"{path}: expected type {schema['type']}, got {type(value).__name__}"]
    if "const" in schema and not _same_json_scalar(value, schema["const"]):
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")
    if "enum" in schema and not any(_same_json_scalar(value, opt) for opt in schema["enum"]):
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: length {len(value)} < minLength {schema['minLength']}")
        if "pattern" in schema and re.search(_adapt_pattern(schema["pattern"]), value) is None:
            errors.append(f"{path}: {value!r} does not match pattern {schema['pattern']!r}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: len {len(value)} < minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: len {len(value)} > maxItems {schema['maxItems']}")
        if schema.get("uniqueItems"):
            keys = [_json_key(item) for item in value]
            if len(keys) != len(set(keys)):
                errors.append(f"{path}: array items must be unique")
        if "items" in schema:
            for idx, item in enumerate(value):
                errors.extend(_validate(item, schema["items"], f"{path}[{idx}]"))
    if isinstance(value, dict):
        for req in schema.get("required", ()):
            if req not in value:
                errors.append(f"{path}: missing required key {req!r}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                errors.append(f"{path}: unexpected additional properties: {sorted(extra)}")
        for key, prop_schema in props.items():
            if key in value:
                errors.extend(_validate(value[key], prop_schema, f"{path}.{key}"))
    if "not" in schema and not _validate(value, schema["not"], path):
        errors.append(f"{path}: matched forbidden 'not' schema")
    for sub in schema.get("allOf", ()):
        errors.extend(_validate(value, sub, path))
    if "if" in schema:
        cond_ok = not _validate(value, schema["if"], path)
        if cond_ok and "then" in schema:
            errors.extend(_validate(value, schema["then"], path))
        elif not cond_ok and "else" in schema:
            errors.extend(_validate(value, schema["else"], path))
    return errors


def _formula_not_pattern(prop_schema: dict[str, Any]) -> str:
    for sub in prop_schema.get("allOf", ()):
        if "not" in sub and "pattern" in sub["not"]:
            pat = sub["not"]["pattern"]
            if pat.startswith("^[=+"):
                return pat
    raise AssertionError(f"missing formula-prefix guard in {prop_schema!r}")


def _assert_primary_types(test: unittest.TestCase, schema: dict[str, Any], where: str) -> None:
    test.assertIn("type", schema, f"{where}: missing primary type")
    if schema["type"] == "object":
        test.assertIs(schema.get("additionalProperties"), False, f"{where}: must set additionalProperties=false")
        for key, prop in schema.get("properties", {}).items():
            _assert_primary_types(test, prop, f"{where}.{key}")
    elif schema["type"] == "array":
        _assert_primary_types(test, schema["items"], f"{where}[]")


class SchemaTests(unittest.TestCase):
    def test_strict_schema_loader_rejects_nonstandard_json(self):
        actual_files = {p.name for p in SCHEMAS_DIR.glob("*.schema.json")}
        self.assertEqual(actual_files, EXPECTED_SCHEMA_FILES)
        for name in EXPECTED_SCHEMA_FILES:
            schema = _load_schema(name)
            self.assertEqual(schema["$schema"], DRAFT07_URI, name)
            raw = (SCHEMAS_DIR / name).read_bytes()
            self.assertTrue(raw.endswith(b"\n"), name)
            self.assertNotIn(b"\r", raw, name)
            self.assertTrue(raw.decode("ascii"), name)

        valid = b'{"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"}'
        for label, bad_raw, pattern in (
            ("bom", b"\xef\xbb\xbf" + valid, "BOM"),
            ("crlf", b'{"a": 1}\r\n', "CR/CRLF"),
            ("dup key", b'{"a": 1, "a": 2}', "duplicate JSON key"),
            ("NaN", b'{"a": NaN}', "invalid JSON constant"),
            ("Infinity", b'{"a": Infinity}', "invalid JSON constant"),
            ("-Infinity", b'{"a": -Infinity}', "invalid JSON constant"),
        ):
            with self.subTest(case=label):
                with self.assertRaisesRegex(CatalogError, pattern):
                    _load_schema_bytes(bad_raw, label)

    def test_structural_and_formula_prefix_parity(self):
        tactic = _load_schema("tactic.schema.json")
        technique = _load_schema("technique.schema.json")
        order = _load_schema("order.schema.json")
        exceptions = _load_schema("reference-exceptions.schema.json")
        retired = _load_schema("retired-uuids.schema.json")

        for name, schema in (
            ("tactic", tactic),
            ("technique", technique),
            ("order", order),
            ("reference-exceptions", exceptions),
            ("retired-uuids", retired),
        ):
            _assert_primary_types(self, schema, name)

        self.assertEqual(tuple(tactic["properties"]), TACTIC_FIELDS)
        self.assertEqual(tuple(tactic["required"]), TACTIC_FIELDS)
        self.assertEqual(tuple(technique["properties"]), TECHNIQUE_JSON_FIELDS)
        self.assertEqual(tuple(technique["required"]), TECHNIQUE_JSON_FIELDS)
        self.assertNotIn("enum", technique["properties"]["tactics"])
        self.assertEqual(set(order["properties"]), {"tactics", "techniques"})
        self.assertEqual(set(order["required"]), {"tactics", "techniques"})
        self.assertEqual(set(exceptions["properties"]), {"schema_version", "findings"})
        self.assertEqual(set(exceptions["required"]), {"schema_version", "findings"})
        self.assertEqual(tuple(exceptions["properties"]["findings"]["items"]["properties"]), REFERENCE_KEYS)
        self.assertEqual(tuple(exceptions["properties"]["findings"]["items"]["required"]), REFERENCE_KEYS)
        self.assertEqual(tuple(retired["properties"]), REGISTRY_KEYS)
        self.assertEqual(tuple(retired["required"]), REGISTRY_KEYS)

        ret_item = retired["properties"]["retired"]["items"]
        ren_item = retired["properties"]["renumbered_ids"]["items"]
        self.assertEqual(tuple(ret_item["properties"]), RETIRED_KEYS)
        self.assertEqual(tuple(ret_item["required"]), RETIRED_KEYS)
        self.assertEqual(tuple(ren_item["properties"]), RENUMBERED_KEYS)
        self.assertEqual(tuple(ren_item["required"]), RENUMBERED_KEYS)
        self.assertEqual(ret_item["properties"]["status"]["enum"], ["deprecated", "revoked"])
        self.assertEqual(ret_item["if"]["required"], ["status"])
        self.assertEqual(ret_item["then"]["properties"]["replaced_by"]["maxItems"], 0)
        self.assertEqual(ret_item["else"]["properties"]["replaced_by"]["minItems"], 1)

        # Verify exact FORMULA_PREFIXES parity across all 32 tactic+technique fields and both reason fields.
        expected_formula = _expected_formula_pattern()
        formula_targets = [
            *(("tactic", k, v) for k, v in tactic["properties"].items()),
            *(("technique", k, v) for k, v in technique["properties"].items()),
            ("retired", "reason", ret_item["properties"]["reason"]),
            ("renumbered", "reason", ren_item["properties"]["reason"]),
        ]
        self.assertEqual(len(formula_targets), 34)
        for owner, field, prop_schema in formula_targets:
            pat = _formula_not_pattern(prop_schema)
            self.assertEqual(pat, expected_formula, f"{owner}.{field}")
            rx = re.compile(pat)
            for prefix in FORMULA_PREFIXES:
                with self.subTest(owner=owner, field=field, prefix=repr(prefix)):
                    self.assertIsNotNone(rx.search(prefix + "x"))
            self.assertIsNone(rx.search("normal"))

        # Verify uniqueItems treats 1 and 1.0 as equal, and distinguishes 1 from True.
        uniq_schema = {"type": "array", "uniqueItems": True}
        self.assertTrue(_validate([1, 1.0], uniq_schema))
        self.assertEqual(_validate([1, True], uniq_schema), [])
        self.assertTrue(_validate(True, {"enum": [1]}))

    def test_regex_behavior_and_whitespace_vectors(self):
        tactic = _load_schema("tactic.schema.json")
        technique = _load_schema("technique.schema.json")
        retired = _load_schema("retired-uuids.schema.json")
        ret_reason = retired["properties"]["retired"]["items"]["properties"]["reason"]
        ren_reason = retired["properties"]["renumbered_ids"]["items"]["properties"]["reason"]

        # Trailing newline / CR rejected on whole-value fields.
        for schema_obj, val in (
            (tactic["properties"]["ID"], "FTA001"),
            (tactic["properties"]["created"], "01/30/2024"),
            (technique["properties"]["id"], "FT001.001"),
            (technique["properties"]["uuid"], SAMPLE_UUID_1),
            (technique["properties"]["stix_id"], f"attack-pattern--{SAMPLE_UUID_1}"),
            (technique["properties"]["name"], "Example"),
            (ret_reason, "Retired"),
        ):
            for suffix in ("\n", "\r"):
                with self.subTest(val=val, suffix=repr(suffix)):
                    self.assertTrue(_validate(val + suffix, schema_obj))

        # Legacy description / detection may carry trailing LF.
        self.assertEqual(_validate("Valid description\n", technique["properties"]["description"]), [])
        self.assertEqual(_validate("Detect\n", technique["properties"]["detection"]), [])

        # Multi-character formula prefixes rejected.
        for bad in ("=SUM(1,2)", "+1+2", "-1", "@cmd", "\tfoo", "\nfoo", "\rfoo", "\uff1d1", "\uff0b1", "\uff0d1", "\uff201"):
            with self.subTest(formula=repr(bad)):
                self.assertTrue(_validate(bad, technique["properties"]["detection"]))
                self.assertTrue(_validate(bad, ret_reason))

        # Reason rejects all 11 line-break/NUL characters in leading, embedded, and trailing positions.
        for reason_schema in (ret_reason, ren_reason):
            for ch in REASON_FORBIDDEN_CHARS:
                for pos, text in (("lead", ch + "ok"), ("mid", "a" + ch + "b"), ("trail", "ok" + ch)):
                    with self.subTest(ch=repr(ch), pos=pos):
                        self.assertTrue(_validate(text, reason_schema))

        # ASCII whitespace trimmed on name/reason; non-ASCII control/BOM chars outside ASCII class do not match WS edge.
        for ws in ASCII_WS_CHARS:
            self.assertTrue(_validate(ws + "ok", technique["properties"]["name"]))
            self.assertTrue(_validate("ok" + ws, technique["properties"]["name"]))
            self.assertTrue(_validate(ws + "ok", ret_reason))
            self.assertTrue(_validate("ok" + ws, ret_reason))
            self.assertTrue(_validate(ws + "ok", ren_reason))
            self.assertTrue(_validate("ok" + ws, ren_reason))
            self.assertTrue(_validate(ws, technique["properties"]["description"]))
        for ch in NON_ASCII_WS_EDGE_CHARS:
            self.assertEqual(_validate(ch + "ok", technique["properties"]["name"]), [])
            self.assertEqual(_validate("ok" + ch, technique["properties"]["name"]), [])
            # Test the whitespace-edge guard directly on reason (\x1c-\x1e and \u0085 are rejected by the line-break guard).
            self.assertEqual(_validate(ch + "ok", ret_reason["allOf"][0]), [])
            self.assertEqual(_validate("ok" + ch, ret_reason["allOf"][0]), [])
            self.assertEqual(_validate(ch + "ok", ren_reason["allOf"][0]), [])
            self.assertEqual(_validate("ok" + ch, ren_reason["allOf"][0]), [])
        # \x1f and \ufeff are accepted by full ret_reason/ren_reason under the explicit ASCII whitespace class
        # (matching Python's strip(ASCII_WHITESPACE) while avoiding ECMA-262 \s).
        for ch in ("\x1f", "\ufeff"):
            self.assertEqual(_validate(ch + "ok", ret_reason), [])
            self.assertEqual(_validate(ch + "ok", ren_reason), [])

    def test_live_corpus_conforms_to_all_schemas(self):
        catalog = load_catalog(ROOT)
        tactic_schema = _load_schema("tactic.schema.json")
        technique_schema = _load_schema("technique.schema.json")
        order_schema = _load_schema("order.schema.json")
        exc_schema = _load_schema("reference-exceptions.schema.json")
        ret_schema = _load_schema("retired-uuids.schema.json")

        order_raw = yaml.load((ROOT / "catalog/order.yaml").read_text(encoding="utf-8"), Loader=StrictLoader)
        self.assertEqual(_validate(order_raw, order_schema), [])
        self.assertEqual(len(catalog.tactics), len(order_raw["tactics"]))
        self.assertEqual(len(catalog.techniques), len(order_raw["techniques"]))
        for tid in order_raw["tactics"]:
            raw = yaml.load((ROOT / f"catalog/tactics/{tid}.yaml").read_text(encoding="utf-8"), Loader=StrictLoader)
            self.assertEqual(_validate(raw, tactic_schema), [], tid)
        for tid in order_raw["techniques"]:
            raw = yaml.load((ROOT / f"catalog/techniques/{tid}.yaml").read_text(encoding="utf-8"), Loader=StrictLoader)
            self.assertEqual(_validate(raw, technique_schema), [], tid)

        exc_path = ROOT / "catalog/reference-exceptions.json"
        self.assertEqual(_validate(_load_schema_bytes(exc_path.read_bytes(), str(exc_path)), exc_schema), [])
        ret_path = ROOT / "catalog/retired-uuids.json"
        self.assertEqual(_validate(_load_schema_bytes(ret_path.read_bytes(), str(ret_path)), ret_schema), [])

    def test_retired_uuids_synthetic_if_then_else(self):
        schema = _load_schema("retired-uuids.schema.json")
        base_ret = {
            "id": "FT050", "uuid": SAMPLE_UUID_1, "status": "deprecated",
            "date": "02/01/2026", "reason": "No longer relevant", "replaced_by": [],
        }
        base_ren = {
            "old_id": "FT051", "uuid": SAMPLE_UUID_2, "date": "02/01/2026", "reason": "Renumbered to FT057",
        }
        self.assertEqual(_validate({"schema_version": 1, "retired": [base_ret], "renumbered_ids": [base_ren]}, schema), [])
        self.assertEqual(_validate({"schema_version": 1, "retired": [{**base_ret, "status": "revoked", "replaced_by": [SAMPLE_UUID_2]}], "renumbered_ids": []}, schema), [])
        # deprecated with replaced_by fails; revoked with empty replaced_by fails; duplicate replaced_by fails.
        self.assertTrue(_validate({"schema_version": 1, "retired": [{**base_ret, "replaced_by": [SAMPLE_UUID_2]}], "renumbered_ids": []}, schema))
        self.assertTrue(_validate({"schema_version": 1, "retired": [{**base_ret, "status": "revoked", "replaced_by": []}], "renumbered_ids": []}, schema))
        self.assertTrue(_validate({"schema_version": 1, "retired": [{**base_ret, "status": "revoked", "replaced_by": [SAMPLE_UUID_2, SAMPLE_UUID_2]}], "renumbered_ids": []}, schema))
        # Missing status reports missing required key (does not falsely satisfy 'then').
        no_status = {k: v for k, v in base_ret.items() if k != "status"}
        errs = _validate({"schema_version": 1, "retired": [no_status], "renumbered_ids": []}, schema)
        self.assertTrue(any("missing required key 'status'" in e for e in errs))

    def test_post_5a_workflow_requires_registry_unconditionally(self):
        workflow = (ROOT / ".github/workflows/catalog.yml").read_text(encoding="utf-8")
        self.assertIn("allow_missing_registry=False", workflow)
        self.assertNotIn("has_base_registry", workflow)
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "post5a"
            _init_git_repo(repo)
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([make_technique()]))
            base = _commit_all(repo, "missing registry")
            with self.assertRaisesRegex(CatalogError, "missing baseline registry"):
                load_base_snapshot(repo, base, allow_missing_registry=False)
