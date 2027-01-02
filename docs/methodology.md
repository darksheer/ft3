# FT3 1.0 Methodology and Inclusion Guide

This guide defines what belongs in the FT3 1.0 (Fraud Tools, Tactics, and Techniques) catalog, how new techniques and sub-techniques are evaluated and structured, and how fraud, risk, detection, and security teams put the framework into practice.

For editing mechanics, YAML invariants, and release procedures, see [CONTRIBUTING.md](../CONTRIBUTING.md) and [docs/development/maintaining.md](development/maintaining.md).

---

## 1. Scope

FT3 1.0 focuses on **digital commerce, online payment processing, merchant/platform onboarding, and payment-service-provider (PSP) fraud**.

### In scope
- Account creation, onboarding, takeover, and privilege misuse across merchants, buyers, platforms, and connected accounts.
- Card-not-present, digital-wallet, instant-payout, buy-now-pay-later (BNPL), refund, and dispute/chargeback abuse.
- Checkout, payment API, billing, and authorization-to-settlement manipulation.
- Identity, biometric, device, telemetry, and document spoofing used to evade digital fraud controls.
- Laundering, structuring, and cash-out flows that traverse online merchants, marketplaces, digital goods, or payment platforms.

### Out of scope for new FT3 1.0 proposals
- Physical branch banking, ATMs, night-deposit drops, and paper-check handling.
- Physical mail theft and shoulder-surfing / PIN-peeking attacks.
- Non-payment securities/equities market manipulation.
- Legacy cellular hardware cloning unrelated to modern digital-commerce authentication.

These exclusions apply to new proposals; pre-existing V1 records are reviewed separately. Keeping FT3 1.0 tightly scoped preserves high signal for engineering, risk, and fraud-operations teams defending online commerce and payment ecosystems.

---

## 2. Inclusion Criteria (Four Gates)

Every proposed technique or sub-technique must pass all four criteria before merge:

1. **Observable digital-commerce behavior:** Describes a repeatable adversary behavior occurring within online commerce, onboarding, account, checkout, dispute, or payout flows — not a generic crime label or unbounded catch-all (for example, avoid vague titles such as *"Bypass Controls"*).
2. **Actionable defensive value:** Provides clear utility for fraud detection, risk rules, model feature design, KYC/KYB controls, or incident response. New submissions **must** include concrete detection guidance (`--detection`) describing observable signals, logs, or behavioral indicators.
3. **Right level of abstraction:** Represents a durable *method* rather than a single vendor tool, temporary exploit script, or one-off fraud ring campaign. Prefer vendor-neutral wording rather than tying descriptions to a single processor's product names.
4. **Original, license-clean evidence:** Authored in original prose grounded in practitioner experience or verified public reporting. Do not copy or closely paraphrase third-party framework text or proprietary internal documentation. Contributions are submitted under the repository's MIT License and Contributor License Agreement (CLA).

---

## 3. Abstraction Bar: Tactics, Techniques, Sub-Techniques, and Procedures

| Level | Question it answers | FT3 example |
| --- | --- | --- |
| **Tactic** (`FTA###`) | *Why* is the adversary acting? (Macro goal) | `FTA007` — Manipulation & Fraudulent Transactions |
| **Technique** (`FT###`) | *How* does the adversary achieve that goal? | `FT036` — Refund Fraud |
| **Sub-technique** (`FT###.###`) | *Which distinct variant* of the parent method is used? | A specific channel or variant with meaningfully different detection signals |
| **Procedure** *(narrative/examples)* | *Exactly how* was it executed in an observed case? | Concrete sequences, tooling patterns, or payout paths inside `description` |

### When to add a sub-technique vs. a new top-level technique
- **Add a sub-technique** when the behavior shares the same primary goal and core mechanism as an existing parent technique, but requires a distinct detection rule, telemetry source, or mitigation (for example, a new phishing delivery channel under `FT016`).
- **Add a new top-level technique** when no existing parent accurately captures the adversary goal or core mechanism without stretching the parent's definition.
- **Update an existing technique** when the behavior is already covered and only needs clearer examples, sharpened scope, or stronger detection signals.

Never mix external framework IDs into FT3 primary keys. FT3 uses its own permanent UUIDv4 identifiers (`uuid` / `stix_id`) and native `FTA###` / `FT###(.###)` display IDs.

---

## 4. Tactic Guide

FT3 1.0 defines 12 tactics in canonical order (`catalog/order.yaml`):

| ID | Tactic | Primary objective in digital commerce |
| --- | --- | --- |
| `FTA001` | Reconnaissance | Gathering target merchant, buyer, API, or control intelligence prior to fraud execution. |
| `FTA002` | Resource Development | Acquiring or cultivating identities, accounts, domains, infrastructure, or collaborators needed for fraud. |
| `FTA003` | Initial Access | Gaining unauthorized entry into buyer, merchant, or platform accounts or intercepting verification steps. |
| `FTA004` | Execution | Running automated scripts or active interactions against checkout, payment, or platform workflows to carry out fraud. |
| `FTA005` | Defense Evasion & Obfuscation | Blending into legitimate traffic, spoofing signals, or suppressing alerts to evade fraud and risk controls. |
| `FTA006` | Lateral Movement & Internal Proliferation | Pivoting across linked accounts, roles, teams, or connected platform entities after initial access. |
| `FTA007` | Manipulation & Fraudulent Transactions | Altering transactions, orders, disputes, authorizations, or payment instruments directly for financial gain. |
| `FTA008` | Command and Control | Maintaining remote direction over compromised accounts, tooling, or automated fraud infrastructure. |
| `FTA009` | Collection & Exfiltration | Harvesting payment credentials, PII, financial reports, or sensitive merchant/customer records. |
| `FTA010` | Financial Evasion, Laundering & Cash-Out | Moving, structuring, routing, or converting illicit proceeds into usable funds or assets. |
| `FTA011` | Impact & Disruption | Disrupting commerce availability, processor standing, or merchant financial operations. |
| `FTA012` | Obfuscation and Destruction of Evidence | Altering logs, records, or audit trails after the fact to impede investigation and attribution. |

---

## 5. Operational Workflows

### Fraud Operations & Investigations
- Tag closed fraud cases with FT3 `uuid` (preferred stable key) and `id` to measure loss concentration by tactic and technique across time.
- Use technique `description` and `detection` fields to draft consistent investigation playbooks and root-cause summaries.

### Detection Engineering & Risk Modeling
- Map every active rule, velocity check, graph signal, and ML model feature set to the FT3 technique(s) it detects.
- Review unmapped or weakly covered techniques to prioritize new telemetry collection and rule development before losses spike.

### Trust, Safety & KYC/KYB Teams
- Cross-check onboarding verification (document, biometric, business-registry, and beneficial-owner checks) against `FTA002`, `FTA005`, and `FTA010` techniques to spot gaps between account creation and payout monitoring.

### Security Operations & Incident Response (SOC / IR)
- Share technique IDs during merchant/platform account-takeover investigations so fraud, risk, and security engineering teams align on one vocabulary without conflating payment abuse with generic IT intrusion labels.

---

## 6. Proposing Additions or Changes

1. Open a structured issue using the repository's issue forms (**New Technique Proposal** or **Update Technique Proposal**) so reviewers have consistent scope, tactic, detection, and rationale details.
2. When submitting a pull request directly, follow [CONTRIBUTING.md](../CONTRIBUTING.md), create records with `python -m ft3_tools new`, run `python -m ft3_tools build`, verify with `python -m ft3_tools fmt --check` and `python -m ft3_tools check`, and inspect your summary with `python -m ft3_tools diff --base origin/master --markdown`.
3. Never modify existing `uuid` or `stix_id` values on continuing techniques. Consult [docs/development/maintaining.md](development/maintaining.md) before renumbering, deprecating, or revoking any technique.
