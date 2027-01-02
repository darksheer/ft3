# Maintaining the FT3 V1 Catalog

This guide documents day-to-day invariants, manual lifecycle playbooks, programmatic update rules, compatibility expectations, and toolchain maintenance for the FT3 1.0 YAML-authored catalog.

- For clean-checkout verification commands, see [verification.md](verification.md).
- For the YAML migration baseline and SHA-256 record, see [yaml-migration.md](yaml-migration.md).
- For general contribution workflow and CLA steps, see [CONTRIBUTING.md](../../CONTRIBUTING.md).
- For scope, inclusion criteria, and operational workflows, see [methodology.md](../methodology.md).
- For optional editor Draft-07 schema hints, see [schemas/README.md](../../schemas/README.md).

> **Governance note:** Items labeled **proposed maintainer policy** or **convention (not enforced)** (such as SemVer release tags, branch protection/`CODEOWNERS` settings, `last_modified` bump/exemption rules, and `order.yaml` insertion grouping) reflect proposed upstream conventions for `stripe/ft3`, not pre-existing enforced tooling. Permanent display-ID reservation and newly minted active successor rules for declared `revoked` entries in `catalog/retired-uuids.json` are enforced by `check_uuid_permanence()` in CI.

---

## Chapter 1: Source-of-Truth Invariants & Validation Traps

The four root catalog files (`FT3_Tactics.json`, `FT3_Techniques.json`, `Fraud Tools Tactics and Techniques - FT3 - Tactics.csv`, and `Fraud Tools Tactics and Techniques - FT3 - Techniques.csv`) are **generated outputs**. Always author changes under `catalog/` and regenerate via `python -m ft3_tools build`.

### Exact field names and scalar conventions

- **Tactics (`catalog/tactics/FTA###.yaml`, 9 fields in order):**
  `ID` (**uppercase**), `stix_id` (must be `''`), `name`, `description`, `url`, `created`, `last_modified`, `domain`, `version`.
- **Techniques (`catalog/techniques/FT###[.###].yaml`, 23 fields in order):**
  `id` (**lowercase**), `stix_id`, `uuid`, `name`, `description`, `url`, `created`, `last_modified`, `domain`, `version`, `tactics`, `detection`, `data sources` (space), `is_sub-technique` (underscore + hyphen), `sub-technique of` (hyphen + space), `defenses_bypassed`, `contributors`, `permissions_required`, `supports_remote`, `system_requirements`, `impact_type`, `effective_permissions`, `relationship_citations`.
- **Quoted string literals:** All field values must load as strings (`str`). Quote booleans and empty values in YAML (`'TRUE'`, `'FALSE'`, `''`) so PyYAML does not parse them as `bool` or `None`.
- **Fixed markers & dates:** `domain` must be `ft3`; `version` must be `V.1`; `name` must be non-empty and trimmed; `description` must be non-empty (trimmed check only — legacy boundary whitespace is preserved); `created` and `last_modified` must be strict zero-padded `MM/DD/YYYY` calendar dates with `created <= last_modified`.
- **Identifier format:**
  - Tactic IDs match `FTA[0-9]{3}\Z` (`FTA000`–`FTA999`; existing live IDs start at `FTA001`).
  - Technique IDs match `FT[0-9]{3}(?:\.[0-9]{3})?\Z` (`FT000`–`FT999`, optional `.000`–`.999`; existing live IDs start at `FT001`).
  - Technique `uuid` values match canonical lowercase RFC 4122 version 4 (`[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z`), are unique across all techniques, and must equal the suffix of `stix_id` (`attack-pattern--<uuid>`).
  - Sub-technique IDs (`"." in id`) require `is_sub-technique: 'TRUE'`; top-level IDs require `is_sub-technique: 'FALSE'`.

### How validation is split in `ft3_tools/catalog.py`

| Stage | What it enforces |
| --- | --- |
| `StrictLoader` / `_load_yaml()` / `parse_yaml_bytes()` | Rejects UTF-8 BOM, CR/CRLF line endings, raw `{U+0085, U+2028, U+2029}` Unicode line separators, YAML anchors/aliases, explicit tags, merge keys, non-string mapping keys, and duplicate keys; translates YAML/encoding/recursion errors into `CatalogError`. |
| `_order()` | `catalog/order.yaml` must contain exact keys `tactics` and `techniques`, each a list of unique strings matching `TACTIC_ID` / `TECHNIQUE_ID`. |
| `_records()` | Rejects symlinks/NTFS junctions and non-regular/non-YAML entries in `catalog/tactics/` and `catalog/techniques/` (regular `.DS_Store` files are tolerated locally); requires exact file-stem match with `order.yaml`, exact key sets, string-only values, valid UTF-8 (rejects lone surrogates), no `\r`, `\x00`, or decoded `{U+0085, U+2028, U+2029}` line separators, no spreadsheet formula prefixes (`=`, `+`, `-`, `@`, `\t`, `\n`, `\r`, `\uff1d`, `\uff0b`, `\uff0d`, `\uff20`), and `ID`/`id` equal to filename stem. |
| `_reference_findings()` | Enforces unique tactic names, empty tactic `stix_id`, `_validate_common()`, unique lowercase UUIDv4s, `stix_id == "attack-pattern--" + uuid`, `is_sub-technique` consistency, and **mandatory parent invariants** (`unexpected-parent`, `missing-parent`, `unknown-parent`, `parent-prefix-mismatch` raise `CatalogError` directly and cannot be allowlisted); emits sortable `unknown-tactic` findings. |
| `_expected_findings()` | Loads `catalog/reference-exceptions.json` with CR/CRLF, duplicate-key, strict RFC 8259 constant (`NaN`/`Infinity`/`-Infinity`), and strict `type(schema_version) is int and == 1` checks; `load_catalog()` fails if actual findings differ from the accepted policy (catching both new and stale exceptions). |
| `_parse_retired_uuids()` / `_validate_registry()` | Loads `catalog/retired-uuids.json` with BOM/CR/duplicate-key/strict-JSON-constant checks, exact key order, canonical ascending sort, single-line `reason` validation, `deprecated`/`revoked` `replaced_by` rules, global ID/UUID disjointness, reference resolution, and iterative cycle detection over the `retired` replacement graph. |

### Exact CI scope for UUID permanence

In [`.github/workflows/catalog.yml`](../../.github/workflows/catalog.yml), the `Check technique UUID permanence` step executes **only** when `github.event_name == 'pull_request' && runner.os == 'Linux' && matrix.python-version == '3.12'`. It unconditionally requires `catalog/retired-uuids.json` on both the base commit (`allow_missing_registry=False`) and `HEAD`. All six matrix cells (`ubuntu-latest`, `macos-latest`, `windows-latest` × Python `3.12`, `3.13`) run `unittest`, `ft3_tools fmt --check`, `ft3_tools check`, `ft3_tools build`, `git diff --exit-code`, and clean working-tree verification; `ubuntu-latest` / Python `3.12` additionally sets `FT3_REQUIRE_SHELL_TESTS=1` to enforce the extracted release-workflow shell tests. `lint` runs `ruff==0.15.10`, SHA-256-verified `actionlint` v1.7.12, and `shellcheck` v0.10.0 on `ubuntu-latest`.

---

## Chapter 2: Manual Lifecycle Playbooks

### Operation 1 — Add a top-level technique

1. Choose the next unused `FT###` ID after checking `catalog/order.yaml`, `catalog/retired-uuids.json`, and git history. Never reuse a retired or previously assigned ID.
2. Mint a fresh lowercase RFC 4122 UUIDv4: `python3 -c "import uuid; print(uuid.uuid4())"` (POSIX) or `python -c "import uuid; print(uuid.uuid4())"` (Windows).
3. Create `catalog/techniques/FT###.yaml` with all 23 fields in exact order:
   - `id`: `FT###`
   - `stix_id`: `attack-pattern--<uuid>`
   - `uuid`: generated lowercase UUIDv4
   - `is_sub-technique`: `'FALSE'`
   - `sub-technique of`: `''`
   - `created` and `last_modified`: both set to today (`MM/DD/YYYY`)
   - `domain`: `ft3`, `version`: `V.1`, `tactics`: exact active tactic `name` in `catalog/tactics/*.yaml`
4. Append `FT###` to `techniques` in `catalog/order.yaml`.
5. Run `python -m ft3_tools build` and verify (Chapter 3).

### Operation 2 — Add a sub-technique

1. Inherit Operation 1's identity and date initialization rules: mint a fresh lowercase RFC 4122 UUIDv4, set `stix_id: attack-pattern--<uuid>`, and set `created == last_modified == today` (`MM/DD/YYYY`).
2. Confirm the parent `FT###` exists as an active top-level technique.
3. Choose the next unused `<parent>.###` ID after checking `catalog/order.yaml`, `catalog/retired-uuids.json`, and git history.
4. Create `catalog/techniques/<parent>.###.yaml` with `is_sub-technique: 'TRUE'` and `sub-technique of: <parent>`.
5. Insert `<parent>.###` in `catalog/order.yaml` immediately after the parent's last existing child (or immediately after the parent itself if it has no children yet) *(maintainer convention — not enforced by `ft3_tools`)*.
6. Run `python -m ft3_tools build` and verify.

### Operation 3 — Edit record content

For updates to `description`, `detection`, `url`, or other metadata fields:
1. Never modify `uuid` or `stix_id`.
2. Bump `last_modified` to the effective edit date (`MM/DD/YYYY`) *(maintainer convention — not enforced by `ft3_tools`)*.
3. Preserve existing trailing newlines or spaces in untouched fields (see Chapter 3).
4. Run `python -m ft3_tools build` and verify.

### Operation 4 — Rename a technique or change its `tactics` value

Both operations preserve `uuid` and `stix_id` unchanged and bump `last_modified` *(maintainer convention — not enforced by `ft3_tools`)*:
- **Name-only edit:** keep the existing `tactics` value and any unchanged accepted exception in `catalog/reference-exceptions.json` (for example, renaming `FT027*` while `"Discovery & Profiling"` remains unresolved).
- **Tactic change:** set `tactics` to an exact active tactic `name` in `catalog/tactics/*.yaml`. If the change resolves an existing accepted exception, remove that finding from `catalog/reference-exceptions.json` in the same PR (stale exceptions fail `load_catalog()`).

### Operation 5 — Rename a tactic vs. renumber a tactic ID

- **Renaming a tactic `name`:**
  1. Update `name` and bump `last_modified` *(convention, not enforced)* in `catalog/tactics/FTA###.yaml`.
  2. Update `tactics:` and bump `last_modified` *(convention, not enforced)* on **every** referencing technique YAML in the same PR.
  3. Reconcile `catalog/reference-exceptions.json` whenever tactic membership changes — **including findings resolved solely by renaming a tactic to match an existing unresolved reference** (hypothetical example: renaming `FTA004` `Execution` → `Discovery & Profiling` resolves all four `FT027*` accepted findings while also requiring `FT065.yaml`'s `tactics` and `last_modified` to be updated to match the renamed tactic; leaving stale exceptions or outdated technique references behind fails `load_catalog()`).
- **Renumbering a tactic `ID` (`FTA###`):**
  There is **no** automated tactic permanence guard in CI, and renumbering a tactic `ID` is a **breaking change** for consumers keying on tactic IDs. Mechanically, in one PR:
  1. Rename `catalog/tactics/<old>.yaml` → `catalog/tactics/<new>.yaml`.
  2. Update its `ID` field and bump `last_modified` *(convention, not enforced)*.
  3. Replace `<old>` with `<new>` in `catalog/order.yaml` under `tactics`.
  *(No technique YAML rewrites are needed for an ID-only change because techniques reference tactic `name`s.)*

### Operation 6 — Renumber a technique ID (single record or parent + children)

Rules for renumbering:
- The target ID must be unused (not in `catalog/order.yaml` or `catalog/retired-uuids.json`). **Never swap two existing IDs** — CI's `check_uuid_permanence()` rejects any changed UUID on an overlapping ID.
- **Mechanical steps for every renumbered record** (standalone top-level, standalone child such as `FT027.001` → `FT027.004`, or each moved record in a parent renumber):
  1. Rename `catalog/techniques/<old>.yaml` → `catalog/techniques/<new>.yaml`.
  2. Update its `id` field (and `sub-technique of` whenever the parent changes).
  3. Replace `<old>` with `<new>` in `catalog/order.yaml`.
  4. Preserve `uuid` and `stix_id` unchanged, and bump `last_modified` *(convention, not enforced)*.
  5. Record the freed `old_id` in `catalog/retired-uuids.json` under `renumbered_ids` (sorted by `(old_id, uuid)`) so it is permanently reserved and never reused.
  6. Rekey any unresolved matching entries in `catalog/reference-exceptions.json` for **every** changed technique ID (including standalone child renumbers such as `FT027.001` → `FT027.004` still referencing `"Discovery & Profiling"` — removing only findings that are actually resolved).
- **Parent technique renumber (e.g., `FT027` → `FT098`):** apply the steps above to the parent **and all children in the same PR** (for example, `FT027.001` → `FT098.001`, updating `sub-technique of` on every child, replacing each entry in `catalog/order.yaml`, recording every freed `old_id` in `renumbered_ids`, rekeying matching unresolved exceptions, and bumping `last_modified` on every modified record while keeping each continuing record's UUID unchanged).

### Operation 7 — Split, merge, deprecate, or retire techniques

- **Terminology (aligned with STIX/ATT&CK):**
  - `deprecated`: retired with no replacement (`replaced_by: []`).
  - `revoked`: replaced, merged, or split into one or more **newly minted** active replacement records (`replaced_by`: sorted list of successor UUIDv4s; *enforced for declared `revoked` entries by `check_uuid_permanence()` — extending the split/merge rule in [README.md](../../README.md). Unlike ATT&CK STIX bundles, FT3 1.0 removes retired rows from the 23-column CSV/JSON and records tombstones in `catalog/retired-uuids.json`.*).
- **Parent disposition rule:** retiring a parent technique requires explicit disposition of every child in the same PR (either retire/revoke each child or renumber/re-parent it to an active top-level technique). Parent integrity is a mandatory `CatalogError` and cannot be allowlisted in `catalog/reference-exceptions.json`.
- **Single-PR checklist:**
  1. Delete the retired YAML file(s).
  2. Remove the retired ID(s) from `catalog/order.yaml`.
  3. Add exact sorted `retired` entry/entries to `catalog/retired-uuids.json` (using immutable successor UUIDv4s in `replaced_by` when `status == "revoked"`).
  4. Create and order replacement YAML record(s) with freshly minted UUIDv4(s) when `status == "revoked"`.
  5. For any child being re-parented to another active top-level technique, apply Operation 6 (rename child YAML, update `id`, `sub-technique of`, `order.yaml`, and `last_modified`, preserve `uuid`/`stix_id`, record its `renumbered_ids` entry, and **rekey** — do not delete — any unresolved exception such as `FT027.001` → `FT098.001` still referencing `"Discovery & Profiling"`).
  6. Remove exceptions from `catalog/reference-exceptions.json` only for **retired** records and **resolved** findings.
  7. Run `python -m ft3_tools build` and verify.
- **Immutability & remedy policy:** once merged under protected integration-branch controls, entries in `catalog/retired-uuids.json` are **permanent and append-only**. `check_uuid_permanence()` rejects edits, deletions, fabricated entries, and retiring the final active technique (while undeclared semantic splits/merges and misclassified `deprecated` entries absorbing content into existing records remain a maintainer-review responsibility). If a technique was mistakenly retired, the remedy is a forward PR adding a new active technique with a fresh UUID and ID. Until STIX retired-object mapping lands, any `retired` entry blocks `export-stix`, `release-assets`, and the live STIX test (`renumbered_ids` alone remains supported); do not merge retirements before that follow-up.
- **Exact `catalog/retired-uuids.json` entry layouts (UTF-8, LF, exact key order, canonical `json.dumps(..., indent=2, ensure_ascii=True) + "\n"`):**
  - `retired` (sorted strictly ascending by `(id, uuid)`): keys `id`, `uuid`, `status` (`"deprecated"` or `"revoked"`), `date` (`MM/DD/YYYY`), `reason` (single-line, ASCII-trimmed, no formula prefix), `replaced_by` (distinct sorted UUIDv4 list; `[]` for `deprecated`, `>= 1` for `revoked`).
  - `renumbered_ids` (sorted strictly ascending by `(old_id, uuid)`): keys `old_id`, `uuid`, `date` (`MM/DD/YYYY`), `reason`.
  ```json
  {
    "schema_version": 1,
    "retired": [
      {
        "id": "FT050",
        "uuid": "11111111-1111-4111-8111-111111111111",
        "status": "revoked",
        "date": "02/01/2026",
        "reason": "Replaced by FT098",
        "replaced_by": [
          "22222222-2222-4222-8222-222222222222"
        ]
      }
    ],
    "renumbered_ids": [
      {
        "old_id": "FT013",
        "uuid": "33333333-3333-4333-8333-333333333333",
        "date": "02/01/2026",
        "reason": "Renumbered to FT099"
      }
    ]
  }
  ```

### Operation 8 — Resolve `catalog/reference-exceptions.json` entries

When resolving accepted legacy findings (such as `FT027`, `FT027.001`, `FT027.002`, and `FT027.003` citing `"Discovery & Profiling"`):
1. Fix the underlying YAML record(s) (or tactic name, per Operation 5).
2. Remove the resolved finding object(s) from `catalog/reference-exceptions.json` in the **same PR** (stale entries fail `ft3_tools check`).
3. Run `python -m ft3_tools build` and verify.

---

## Chapter 3: Programmatic & Bulk Update Contract

When running scripted or bulk updates:

1. **Edit source files only:** mutate `catalog/**/*.yaml` (and `catalog/order.yaml` / `catalog/reference-exceptions.json` / `catalog/retired-uuids.json` only when required). Never hand-edit root JSON/CSV files.
2. **Validate first & unwrap `MappingProxyType`:** call `load_catalog(root)` before mutating. Records returned by `load_catalog()` are read-only `MappingProxyType` views — always convert each record with `dict(record)` before calling `yaml.safe_dump()`.
3. **Reject Unicode line separators (`{U+0085, U+2028, U+2029}`) at three boundaries:**
   PyYAML `6.0.3` treats `U+0085`, `U+2028`, and `U+2029` as YAML line-break characters and may normalize or drop following whitespace depending on scalar context, or emit them literally via `safe_dump(..., allow_unicode=True)`. (Live catalog check: zero files contain any of these three characters, literally or escaped.)
   - *(a) Raw UTF-8 YAML source bytes* across `catalog/**/*.yaml` before calling `load_catalog()`.
   - *(b) Decoded string values* (blocking YAML-escaped `"\N"`, `"\L"`, and `"\P"`, which decode to `U+0085` / `U+2028` / `U+2029`).
   - *(c) Serialized UTF-8 output bytes* **before writing** to disk.
   *(Checks (a) and (b) are enforced directly by `ft3_tools/catalog.py` across `check`, `fmt`, and `new`; YAML-writing callers — `fmt`, `new`, and independent bulk scripts — remain responsible for check (c) because `ft3_tools check` renders JSON/CSV, not YAML.)*
4. **Canonical serialization & runtime round-trip check:**
   Serialize each YAML document with `yaml.safe_dump(dict(record), sort_keys=False, allow_unicode=True)` in memory as UTF-8 with LF (`newline="\n"`). For **every generated YAML file** (`catalog/{tactics,techniques}/*.yaml` and `catalog/order.yaml`), validate no literal `{U+0085, U+2028, U+2029}` appears in the generated bytes, re-parse with `StrictLoader`, and run an **explicit runtime check raising `CatalogError`** (never Python `assert`, which is stripped under `python -O`):
   ```python
   if not isinstance(reparsed, dict) or list(reparsed.keys()) != list(expected.keys()) or reparsed != expected:
       raise CatalogError("serialized YAML round-trip mismatch")
   ```
   Also confirm no `{U+0085, U+2028, U+2029}` appears in decoded values, and abort before writing on any mismatch. This catches empty/sequence reparses, potentially lossy escaped `\N` round-trips, and literal `\L`/`\P` emission.
5. **Preserve legacy boundary whitespace:** never call `strip()`, `lstrip()`, or `rstrip()` on `description` or `detection` in bulk scripts. The live catalog contains 29 records with legacy boundary whitespace (22 `description` + 7 `detection`, zero overlap), including trailing LF characters, trailing spaces on `FT005.001` and `FT016.002`, and leading spaces on `FT014` and `FT016`.
6. **Protect existing identities:** treat `uuid` and `stix_id` as read-only for existing records. Call `uuid.uuid4()` only for brand-new records, and never derive UUIDs from `id`, `name`, or other taxonomy versions.

### Built-in authoring helpers (`fmt`, `new`, `diff`)

- **Format (`fmt [--check] [--root PATH]`):** formats `catalog/order.yaml` (canonical `tactics` then `techniques` key order), all `catalog/{tactics,techniques}/*.yaml`, and `catalog/retired-uuids.json` (excluding `catalog/reference-exceptions.json`). Exits `3` with `--check` when any file is non-canonical.
- **Create (`new --name NAME --tactic TACTIC --description TEXT [--parent FT###] [--detection TEXT] [--date MM/DD/YYYY] [--root PATH]`):** allocates the next monotonic ID across `active ∪ retired ∪ renumbered_ids` (skipping gaps, rejecting `> 999`), mints a fresh disjoint UUIDv4/`stix_id`, inserts into `catalog/order.yaml` (appending top-level IDs; inserting sub-techniques after the parent's last existing child), validates the combined catalog via `load_catalog()` before committing, and preserves/reports recovery paths on pre-commit or post-commit errors. Always run `python -m ft3_tools build` afterwards.
- **Diff (`diff --base REF [--json | --markdown] [--allow-missing-registry] [--root PATH]`):** compares technique record content, identities, and registry additions against a Git baseline (unified `schema_version: 1` JSON or readable Markdown release-notes summary; enforces append-only registry equality). Scope covers technique records and the registry only — it **excludes** tactic edits and pure technique row-order changes. `--allow-missing-registry` is an explicit opt-in for inspecting pre-registry history.
- **Reliability boundary:** `StagedTransaction` provides deterministic rollback and diagnostic preservation for any single `OSError`, validation error, or `KeyboardInterrupt` inside transactional operations. Asynchronous interrupts at the context-manager entry/exit handoff or during `os.open` acquisition, 2+ interrupts during failure recovery, concurrent external writers, and `SIGKILL`/power loss are best-effort (recover manually using retained `.ft3-*` files).

### Mandatory pre-commit verification workflow

In a clean Python 3.12+ environment, install both the runtime dependency ([`requirements.txt`](../../requirements.txt), `PyYAML==6.0.3`) and the pinned dev-only linter (`ruff==0.15.10`, matching [`.github/workflows/catalog.yml`](../../.github/workflows/catalog.yml)):

```sh
(
  set -eu
  unset PYTHONPATH PYTHONHOME
  export PYTHONNOUSERSITE=1
  export PYTHONUTF8=1
  python3 -m venv .venv
  .venv/bin/python -m pip --isolated install --no-cache-dir --disable-pip-version-check \
    '--only-binary=:all:' --index-url https://pypi.org/simple -r requirements.txt ruff==0.15.10
)
```

1. Regenerate outputs and stage your intended source and generated changes:

   ```sh
   .venv/bin/python -m ft3_tools build
   git add <intended-files>
   ```

2. Verify the staged tree inside a subshell (so `set -eu` does not exit your interactive shell on failure; separate commands stop immediately if any check fails):

   ```sh
   (
     set -eu
     unset PYTHONPATH PYTHONHOME
     export PYTHONNOUSERSITE=1
     export PYTHONUTF8=1
     .venv/bin/ruff check --no-cache ft3_tools tests
     .venv/bin/python -m unittest discover -s tests -v
     .venv/bin/python -m ft3_tools fmt --check
     .venv/bin/python -m ft3_tools check
     .venv/bin/python -m ft3_tools build
     git diff --exit-code
     untracked=$(git ls-files --others --exclude-standard)
     test -z "$untracked"
     git diff --cached --stat
   )
   ```

On Windows (PowerShell), use `.venv\Scripts\python.exe` and `.venv\Scripts\ruff.exe` with the same environment setup shown in [verification.md](verification.md), and check unstaged changes, untracked files (such as an unstaged new YAML record), and staged content separately — `git diff --cached` excludes untracked files:

```powershell
git diff --exit-code
if ($LASTEXITCODE -ne 0) { throw "Unstaged changes remain" }
$untracked = git ls-files --others --exclude-standard
if ($LASTEXITCODE -ne 0) { throw "Cannot list untracked files" }
if ($untracked) { throw "Untracked files remain" }
git diff --cached --stat
```

---

## Chapter 4: Versioning, Releases & Consumer Compatibility (Proposed Maintainer Policy)

This chapter records **proposed maintainer policies** for `stripe/ft3` beyond current v1 enforcement.

### Record `version: "V.1"` vs. release tags

- **`version: "V.1"`** inside every tactic and technique record is a **schema marker** kept constant on all FT3 1.0 edits. Changing it fails `_validate_common()` in `ft3_tools/catalog.py`.
- **Release tags (`vMAJOR.MINOR.PATCH`)** are a separate, proposed repository-level release versioning mechanism (not yet active on `stripe/ft3`).

### `last_modified` update rule

- Ordinary record edits (content, name, tactic, ID, or metadata value changes) **always** bump `last_modified` to the effective edit date (`MM/DD/YYYY`).
- Explicitly approved **bulk schema or identifier migrations** (such as the UUIDv4 backfill) may leave `last_modified` unchanged, paired with a snapshot-backfill notice in release/PR notes.
- Because `MM/DD/YYYY` is date-only, it cannot distinguish multiple edits on the same calendar day. Consumers requiring exact full-snapshot deltas should compare published artifact SHA-256 hashes (or combine tactic comparison and ordered record-list comparison with `ft3_tools diff --base`, which excludes tactic edits and pure row-order changes).

### Compatibility matrix

- **Breaking (requires a new major version):** reordering, removing, or renaming **any of the 23 existing technique CSV columns (columns 1–23, including `uuid` at column 23) or any of the 9 tactic columns**; renaming existing JSON keys; changing `MM/DD/YYYY` format; changing tactic `ID`s; or changing JSON/CSV wire dialects.
- **Non-breaking / coordinated schema evolution:** adding new techniques or tactics, prose fixes, or coordinated addition of a new JSON key paired with trailing CSV column #24+.

> **Two implementation traps before adding technique field #24+:**
> 1. **`TECHNIQUE_CSV_FIELDS` derivation:** [`ft3_tools/catalog.py`](../../ft3_tools/catalog.py) currently derives `TECHNIQUE_CSV_FIELDS` as `(all non-uuid JSON fields) + ("uuid",)`. Appending a field to `TECHNIQUE_JSON_FIELDS` would shift `uuid` from column 23 to column 24 (a breaking CSV change caught by `tests/test_export.py`). Any additive field must change the derivation to `(existing_non_uuid_fields) + ("uuid",) + NEW_FIELDS`, add a regression test asserting `TECHNIQUE_CSV_FIELDS[22] == "uuid"`, include a new-record constructor default or CLI flag, a 24-field creation regression test, and predecessor comparison coverage, and update all active technique YAML records (checked dynamically against `catalog/order.yaml`), `catalog.py`, `export.py`, [`ft3_tools/author.py`](../../ft3_tools/author.py), schemas, tests, and docs in the same PR.
> 2. **Historical baseline compatibility:** A strict historical baseline loader enforcing only the current field set will break PR permanence checks and diffs across a 23-field → 24-field transition unless it ships in the same PR with version-aware schema acceptance (still rejecting arbitrary missing/unknown keys), explicit missing-field diff semantics, and cross-version regression fixtures.

### Enforcement review boundary (proposed repository settings)

Because `pull_request` CI ordinarily runs against the PR merge commit (with the repository on `PYTHONPATH`), permanent append-only guarantees scoped to **reviewed integration snapshots** require repository governance settings:
- Protected integration branch (`master`) with required status checks, up-to-date merge checks, and dismissal of stale approvals on relevant changes.
- Default `*` `.github/CODEOWNERS` rule on the base branch listing valid owners with write access (covering `.github/CODEOWNERS`, `.github/workflows/**`, `ft3_tools/**`, `tests/**`, and `requirements.txt`, with reviewed exceptions only for inert content) and **"Require review from Code Owners"** enabled.
- Compatible merge policy (**merge commits or squash merges only** — disallowing multi-commit rebase/fast-forward merges on `master`).
- Rule bypasses (including administrators) and direct pushes disabled.

### FT3 v1 ↔ v2 boundary

FT3 1.0 UUIDv4 identifiers are self-contained and independent of any future taxonomy versions. Any cross-version mapping must live one-way in the newer taxonomy and reference v1 UUIDs without rewriting them.

---

## Chapter 5: Toolchain & CI Maintenance Cadence

- **Dependencies & external tools:** keep `PyYAML==6.0.3` as the sole runtime dependency in [`requirements.txt`](../../requirements.txt) and `ruff==0.15.10` as dev-only lint. Verify `--only-binary=:all:` wheels exist on Linux, macOS, and Windows before bumping Python versions (for example, adding Python `3.14`). Running the Git-backed snapshot/continuity helpers and full test suite also requires the `git` executable (**Git ≥ 2.31** for `git rev-parse --path-format=absolute`).
- **GitHub Actions pins:** review the full-SHA-pinned actions (`actions/checkout`, `actions/setup-python`) in [`.github/workflows/catalog.yml`](../../.github/workflows/catalog.yml) and (`actions/upload-artifact`, `actions/download-artifact`) in [`.github/workflows/release.yml`](../../.github/workflows/release.yml) quarterly for security updates and Node runtime compatibility.
- **Line endings & temp files:** keep [`.gitattributes`](../../.gitattributes) (`* text=auto eol=lf` and `*.csv -text whitespace=cr-at-eol`) intact so Windows checkouts preserve CSV CRLF wire format without spurious diffs. Keep [`.gitignore`](../../.gitignore) free of any `.ft3-*` ignore rule so any leaked staging or backup file remains visible in `git status`.

---

## Chapter 6: Release Automation & Recovery Runbook (Maintainer-Gated)

[`.github/workflows/release.yml`](../../.github/workflows/release.yml), [`ft3_tools/release.py`](../../ft3_tools/release.py), and the `release-filter` / `release-assets` CLI subcommands implement deterministic, monotonic FT3 1.0 releases. Enabling production releases on `stripe/ft3` requires explicit maintainer sign-off and adding `version:` to [`CITATION.cff`](../../CITATION.cff).

### CLI subcommands

- `python -m ft3_tools release-filter --input FILE --output FILE [--root PATH]` — validates paginated GitHub Releases JSON (`draft == false && prerelease == false`) and writes a sorted canonical array of stable `vMAJOR.MINOR.PATCH` tags (exit `0` / `1` / `2` / `130`; `--root` is accepted for CLI consistency and unused).
- `python -m ft3_tools export-stix --tag vX.Y.Z --out-dir DIR [--root PATH]` — renders a deterministic STIX 2.1 bundle (`FT3_STIX.json`) using authored technique UUIDv4 `stix_id` values and catalog-derived `.000Z` UTC timestamps, writing safely outside the repository root (fails closed if `catalog/retired-uuids.json` contains retired entries until historical metadata lookup is defined).
- `python -m ft3_tools release-assets --tag vX.Y.Z --out-dir DIR --published-tags FILE [--root PATH]` — validates clean Git provenance (isolated from replace refs and `info/grafts`, zero `assume-unchanged`/`skip-worktree` flags, exact `HEAD` `catalog/` blob match rejecting `.DS_Store`, fresh generated root artifacts), monotonic `previous_tag`, `CITATION.cff` `version:` and `date-released >= prev_commit_date_utc`, and in-memory `FT3_STIX.json`/`diff.json`/`manifest.json`/`SHA256SUMS` before creating `--out-dir` strictly outside the repository root and writing the 9 space-free release assets.

### Repository settings prerequisites (3 separate rulesets)

1. **Protected `master` ruleset:** required status checks, up-to-date merge checks, dismissal of stale approvals on relevant changes, default `*` `.github/CODEOWNERS` on the base branch, **"Require review from Code Owners"**, merge commits or squash merges only (no multi-commit rebase/fast-forward merges), and zero rule bypasses (including admins).
2. **`v*` tag creation ruleset:** restrict creations with designated release maintainers as the only bypass actors.
3. **`v*` tag mutation ruleset:** restrict updates and deletions with no routine bypasses.

Also enable **GitHub immutable releases** and follow a **workflow-only publication policy** (no concurrent manual UI releases). Optionally require a GitHub Environment approval gate on the `publish` job.

### Rehearsal path & pushing tags

- Before production use, rehearse both `workflow_dispatch` (dry-run only; never publishes) and a controlled tag-triggered `publish` run in a **disposable rehearsal repository** whose default branch is `master`.
- Push **one production tag at a time** and confirm its workflow run appears (GitHub suppresses push events when more than 3 tags are pushed simultaneously).
- `release.yml` uses `concurrency.queue: max` (up to 100 pending production runs; separate group for dry-runs). `.github/actionlint.yaml` narrowly ignores only `actionlint` v1.7.12's diagnostic for `concurrency.queue`.

### Recovery runbook (interrupted, cancelled, or suppressed runs)

- **Failed or cancelled run:** inspect release and draft state first. If `gh release create` failed mid-upload leaving a partial draft, delete the draft explicitly (never overwrite automatically). Respect GitHub's **30-day workflow re-run limit**, **50-rerun maximum per run**, and this workflow's **7-day build-artifact retention**. Permit a publish-only re-run **only** when Job 1 (`build`) succeeded, the build artifact is still retained (≤7 days), and its `prev_tag`/`prev_commit` remain current. Otherwise run a full workflow re-run (within 30 days / 50 reruns and still monotonic), or cut a new higher version.
- **Suppressed event (>3 tags pushed together):** no run exists to re-run and `workflow_dispatch` is dry-run only; recover via a separately authorized unpublished-tag procedure (aligned with the `v*` mutation ruleset) or cut a new higher version.
- **Already-published immutable release:** never move the tag or overwrite release assets.
