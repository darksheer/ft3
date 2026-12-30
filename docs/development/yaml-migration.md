# FT3 V1 YAML migration record

The source snapshot is commit `ed8f3db758cb6ad280f11c3a830a79e1bc9428b0`.

Both the 12 tactic records and the 137 technique records were imported verbatim into YAML with zero value changes. All four generated root catalog files were byte-for-byte identical before and after migration:

| File | Before SHA-256 | After SHA-256 |
| --- | --- | --- |
| `FT3_Tactics.json` | `71515ae149bb6ea5fcb113637c445c49c7eedb130d9ba311acecbc26cfbe5671` | `71515ae149bb6ea5fcb113637c445c49c7eedb130d9ba311acecbc26cfbe5671` |
| `FT3_Techniques.json` | `96eb24efe38e0e96552f82e466e0f655b0a217eb94e61312c3c12bb054fce8f7` | `96eb24efe38e0e96552f82e466e0f655b0a217eb94e61312c3c12bb054fce8f7` |
| `Fraud Tools Tactics and Techniques - FT3 - Tactics.csv` | `a7cc2107dd4526da62d9e05b2eb95691f0957220b40c7f44191166458956963f` | `a7cc2107dd4526da62d9e05b2eb95691f0957220b40c7f44191166458956963f` |
| `Fraud Tools Tactics and Techniques - FT3 - Techniques.csv` | `08f9805cea7c04bd7982e601dc81892970e4a21a60ffa2051d837975bc1b544b` | `08f9805cea7c04bd7982e601dc81892970e4a21a60ffa2051d837975bc1b544b` |

Record order (including `FT056` between `FT036` and `FT037`), all field names, scalar strings, text whitespace, and wire dialects are preserved verbatim:

- JSON: 4-space indentation, ASCII escaping (`ensure_ascii=True`), LF line endings, no trailing newline. Techniques carry `uuid` at key #3 (after `stix_id`, 23 keys total).
- CSV: CRLF row endings, minimal quoting, embedded LF preserved inside quoted cells, no trailing CRLF. Techniques carry `uuid` at column #23 (last column, preserving columns 1–22).

## Remaining legacy reference exceptions

The catalog retains 4 known reference findings, recorded in `catalog/reference-exceptions.json`:

- `FT027`, `FT027.001`, `FT027.002`, and `FT027.003` cite tactic `Discovery & Profiling`, which is absent from `FT3_Tactics.json`.

This migration does not alter those four tactic assignments. Any new, modified, or removed finding fails `python -m ft3_tools check` unless `catalog/reference-exceptions.json` is explicitly updated in review.

## Scope

Per-technique `uuid` and `stix_id` were adopted prior to this migration and are preserved verbatim; STIX bundle generation and tactic STIX IDs remain outside this migration. See [verification.md](verification.md) for how to verify changes.
