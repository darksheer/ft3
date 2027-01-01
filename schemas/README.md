# FT3 V1 JSON Schemas (Draft-07)

These [JSON Schema Draft-07](https://json-schema.org/draft-07/schema) files provide fast editor feedback for the authored FT3 V1 catalog under `catalog/`.

- Do **not** add `# yaml-language-server:` comments into `catalog/**/*.yaml`.
- Do **not** add `$schema` keys into `catalog/*.json` (strict key validation rejects extra keys).

## VS Code Configuration

Add the following to your local `.vscode/settings.json` (with the Red Hat YAML extension installed for YAML files):

```json
{
  "yaml.yamlVersion": "1.1",
  "yaml.schemas": {
    "./schemas/tactic.schema.json": "catalog/tactics/*.yaml",
    "./schemas/technique.schema.json": "catalog/techniques/*.yaml",
    "./schemas/order.schema.json": "catalog/order.yaml"
  },
  "json.schemas": [
    {
      "fileMatch": ["catalog/reference-exceptions.json"],
      "url": "./schemas/reference-exceptions.schema.json"
    },
    {
      "fileMatch": ["catalog/retired-uuids.json"],
      "url": "./schemas/retired-uuids.schema.json"
    }
  ]
}
```

## Three Validation Tiers

1. **Editor hints (these Draft-07 schemas)** — fast feedback only.
   - Whitespace patterns use the explicit ASCII class `[ \t\n\r\f\v]` to avoid Python vs. ECMA-262 divergence on `\x1c`–`\x1f`, `\x85`, and `\ufeff`. This intentionally differs from Python's full Unicode `str.strip()` for `name`/`description` (`reason` uses the same ASCII whitespace set in `_validate_reason()`).
   - Ordinary Python `jsonschema` consumers apply Python `$` semantics on trailing newlines unless adapted to `\Z`.
   - `tactics` in `technique.schema.json` intentionally has **no** `enum` so legacy `FT027*` records (`"Discovery & Profiling"`) stay valid.
2. **Local Python (`python -m ft3_tools check`)** — **authoritative** for single-snapshot integrity:
   - Cross-record rules: `tactics` membership, `stix_id == "attack-pattern--" + uuid`, `is_sub-technique` ↔ `id`, `sub-technique of` ↔ `id`, filename-to-ID equality, `order.yaml` vs. disk, tactic-name uniqueness, UUID uniqueness, mutually disjoint display IDs across active/retired/renumbered (with active and retired UUIDs disjoint, and renumbered entries retaining known active or retired UUIDs), cycle detection, and stale reference exceptions.
   - YAML anchors/aliases/tags/merge keys/duplicate keys, BOM/CR/NUL/lone-surrogate rejection, and registry `reason` line-separator validation (lone-surrogate rejection on `reason` is enforced in Python only). *Note: serialized YAML output validation belongs to YAML-writing callers and independent bulk scripts, because `ft3_tools check` renders JSON/CSV, not YAML.*
   - Real calendar dates and `created <= last_modified`.
   - Strict Python `int` type for `schema_version` (rejecting JSON `1.0`, which JSON Schema Draft-07 treats as an integer — applies to both `catalog/reference-exceptions.json` and `catalog/retired-uuids.json`).
   - Canonical ascending sorting specifically for `catalog/retired-uuids.json` (`retired`, `renumbered_ids`, `replaced_by`). *(`_order()` preserves authored order; `_expected_findings()` normalizes parsed findings before comparison.)*
3. **Git-based CI (`check_uuid_permanence`)** — authoritative for cross-commit history: append-only registry preservation, fabricated-entry rejection, active/fresh-UUID `revoked` successor enforcement, and ID-swap rejection.

## Test Verification

`tests/test_schemas.py` validates all five schemas with the Python standard library only (zero `jsonschema` dependency), checking RFC 8259 JSON plus project policy (no BOM/CR, duplicate keys, or `NaN`/`Infinity`/`-Infinity`), exact key and `FORMULA_PREFIXES` parity with `ft3_tools/catalog.py`, regex behavior (including `\Z` anchoring), live corpus compatibility against all authored YAML records and JSON control files, and synthetic `retired-uuids` positive/negative fixtures.
