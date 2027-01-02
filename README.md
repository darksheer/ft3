# FT3: Fraud Tools, Tactics, and Techniques Framework

## Overview

Fraud Tools, Tactics, and Techniques (FT3) is Stripe's adaptation of ATT&CK-style security frameworks, specifically designed to enhance our understanding of the tactics, techniques, and procedures (TTPs) used by actors in fraudulent activities. Developed as a resource for combating financial crime and improving organizational fraud prevention, FT3 serves a variety of stakeholders across the Fraud ecosystem.

## Why FT3?

Fraud is an ever-evolving threat that necessitates a structured approach for organizations to adapt and respond effectively. By documenting the common tactics and techniques used by fraudsters, FT3 helps organizations to:

- **Understand the Fraud Landscape:** Gain insights into the tactics and techniques that fraudsters leverage.
- **Identify Security Gaps:** Discover shortcomings in current security measures to enhance defenses.
- **Develop Detection Mechanisms:** Establish precise detection capabilities tailored to counter current fraud tactics.
- **Improve Incident Response:** Enhance processes for responding to fraud incidents efficiently.
- **Foster Collaboration:** Share knowledge and insights within the fraud prevention community to strengthen collective defenses.

## Components of FT3

### 1. **Tactics**
High-level categories representing various phases or goals within the fraud lifecycle. Each tactic delineates specific objectives pursued by fraudsters.

**Example:** 
- **Initial Access:** Gaining unauthorized access to user accounts to execute fraudulent transactions.

### 2. **Techniques**
Methods or modes of operation fraudsters use to achieve their objectives under each tactic. Techniques can vary in complexity and sophistication.

**Example:** 
- **Account Takeover:** Using stolen credentials to gain control over a user's account for malicious purposes, such as transferring funds or making unauthorized purchases.

### 3. **Procedures**
Specific implementations of techniques that detail the exact methods actors use within the context of fraud, often involving unique tools and sequences of actions.

**Example:**
- **Phishing Scheme:** Crafting a fake email that appears legit to trick users into providing their login information.

### 4. **Indicators of Compromise (IOCs)**
Details that suggest fraudulent activity, such as unusual transaction patterns or changes in account behavior.

**Example:**
- **Unusual Purchase Locations:** Transactions occurring in locations that do not match the user's typical behavior, indicating potential fraud.

### 5. **Mitigations**
Proactive actions organizations can adopt to decrease the risk or impact of fraud.

**Example:**
- **Two-Factor Authentication (2FA):** Implementing extra security layers that require a second form of verification to access accounts.

### 6. **Detection**
Mechanisms for identifying potential fraud through analysis of transaction patterns and customer behaviors.

**Example:**
- **Anomaly Detection Algorithms:** Using machine learning models to identify deviations from normal purchasing behavior.

### 7. **Response**
Predefined procedures for organizational response to detected fraud events, aimed at minimizing impact and facilitating recovery.

**Example:**
- **Fraud Investigation Protocol:** Steps for initiating a fraud investigation when suspicious transactions are flagged.

This enhanced context focuses on the specific tactics, techniques, and procedures related to fraud, making it more applicable to your goals.

## Date format

The `created` and `last_modified` fields in `FT3_Tactics.json`, `FT3_Techniques.json` and the matching CSV files are calendar dates written month first as `MM/DD/YYYY`, with a zero-padded month and day and a four-digit year. For example, `01/30/2024` is January 30, 2024. The values are not ISO 8601 and carry no time or time zone.

## Technique identifiers

Every technique and sub-technique in `FT3_Techniques.json` and the techniques CSV has a permanent identifier, published in two forms that always carry the same UUID:

- `uuid` is the bare lowercase RFC 4122 version 4 UUID, for example `fdbe5447-22b7-4400-9437-93a28f4753a2`. In the JSON it follows `stix_id`; in the CSV it is the last column (column 23), keeping the positions of columns 1 through 22 unchanged.
- `stix_id` is the same UUID written as a STIX 2.1 identifier, for example `attack-pattern--fdbe5447-22b7-4400-9437-93a28f4753a2`.

Use these, rather than `id` or `name`, as the key when you need to track a technique across updates. The identifier stays with its technique when the name, description, tactic, or `id` changes. If techniques are split or merged, each resulting technique gets a new identifier. If a technique is ever removed, its identifier is not reused. Because `last_modified` is unchanged on existing techniques, incremental consumers synced through the latest date should run one full snapshot backfill keyed on `id` before switching to `uuid`-based tracking.

The values are independent random RFC 4122 version 4 UUIDs assigned once for FT3 1.0 and stored in these files. Treat them as opaque and always read them from the files rather than deriving them from other fields or other taxonomy versions. Tactics (`FT3_Tactics.json`) do not receive UUIDs here; their `stix_id` field stays empty for a separate decision.

When proposing a new technique in a pull request, generate a fresh lowercase RFC 4122 version 4 UUID and populate both `uuid` and `stix_id`:

- macOS/Linux: `python3 -c "import uuid; print(uuid.uuid4())"`
- Windows: `python -c "import uuid; print(uuid.uuid4())"`

The four root JSON and CSV files are generated from `catalog/tactics/*.yaml` and `catalog/techniques/*.yaml` via `python -m ft3_tools build`. Always edit `uuid` and `stix_id` in the YAML source files rather than hand-editing the generated outputs.

## Contributing

We welcome contributions to the FT3 framework from the community! Records are authored as one YAML file per tactic or technique under `catalog/` (with retired and renumbered technique IDs tracked in `catalog/retired-uuids.json`); the four JSON and CSV files at the repository root are generated from that source. Building and checking require only this repository, Python 3.12 or newer, and the dependency in `requirements.txt` (running the full Git-backed test suite also requires Git 2.31 or newer).

macOS/Linux:

```sh
python3 -m venv .venv &&
  .venv/bin/python -m pip install -r requirements.txt &&
  .venv/bin/python -m unittest discover -s tests -v &&
  .venv/bin/python -m ft3_tools check
```

Windows (PowerShell):

```powershell
& {
  python -m venv .venv
  if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
  .venv\Scripts\python.exe -m pip install -r requirements.txt
  if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
  .venv\Scripts\python.exe -m unittest discover -s tests -v
  if ($LASTEXITCODE -ne 0) { throw "tests failed" }
  .venv\Scripts\python.exe -m ft3_tools check
  if ($LASTEXITCODE -ne 0) { throw "check failed" }
}
```

After editing YAML, run `.venv/bin/python -m ft3_tools build` (macOS/Linux) or `.venv\Scripts\python.exe -m ft3_tools build` (Windows) and include the generated changes. See [the methodology guide](docs/methodology.md) for scope and inclusion criteria, [the migration record](docs/development/yaml-migration.md) for the migration hashes and the four remaining legacy reference exceptions, and [the maintenance guide](docs/development/maintaining.md) for day-2 editing, lifecycle, and compatibility rules. Technique `uuid` and `stix_id` values are stored in YAML, and deterministic STIX 2.1 bundles (`FT3_STIX.json`) can be exported via `python -m ft3_tools export-stix --tag vX.Y.Z --out-dir DIR` (and are included in release bundles). Tactic `stix_id` values in `FT3_Tactics.json` remain empty pending a separate decision; exported tactic STIX IDs in `FT3_STIX.json` are provisional UUIDv5 values derived from tactic IDs.

Please see the [CONTRIBUTING](CONTRIBUTING.md) file for further details.

## Security
Please see the [SECURITY](SECURITY.md) file for further details.

## Code of Conduct
Please see the [CODE_OF_CONDUCT](CODE_OF_CONDUCT.md), file for further details.

## Contact Information

For further inquiries about the FT3 framework, please reach out to intel [at] stripe.com

## Notice
Please see the [LICENSE](LICENSE.md), [CODE_OF_CONDUCT](CODE_OF_CONDUCT.md), [CONTRIBUTING](CONTRIBUTING.md), and [SECURITY](SECURITY.md) files for further details.

Copyright © 2024-2025 Stripe Inc. All rights reserved.
