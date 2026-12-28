# GenomeGuard

[![CI](https://github.com/kaustubhdua/GenomeGuard/actions/workflows/ci.yml/badge.svg)](https://github.com/kaustubhdua/GenomeGuard/actions/workflows/ci.yml)
[![Security verification](https://github.com/kaustubhdua/GenomeGuard/actions/workflows/security.yml/badge.svg)](https://github.com/kaustubhdua/GenomeGuard/actions/workflows/security.yml)
[![Live acceptance](https://github.com/kaustubhdua/GenomeGuard/actions/workflows/live-acceptance.yml/badge.svg)](https://github.com/kaustubhdua/GenomeGuard/actions/workflows/live-acceptance.yml)
[![License: All rights reserved](https://img.shields.io/badge/License-All%20rights%20reserved-red.svg)](LICENSE)

**Current project status (15 November 2026):** exact-main commit `77c2f9c9303ec1f3373c647810282f930a5b9cc4` has passed all seven GitHub check runs, including backend/PostgreSQL/tenant-isolation tests, encrypted backup/restore CI exercise, evaluation/demo, browser/responsive/accessibility checks, CodeQL, secret scanning, dependency audit, deployment configuration and synthetic-demo acceptance. Vercel production and the primary Render service are both live on this commit. The Render health-check path still needs the dashboard setting `/health/live`. See the [final release evidence and remaining acceptance gates](docs/final-release-evidence-2026-11-15.md). This is a verified synthetic-data research prototype, not an institutional, clinical, or certified production system.

**Deployment evidence (15 November 2026):** Vercel production deployment `dpl_BMjSJvtQAPzb8irCE5pRbNmDe7ha` and Render deployment `dep-dbsbjjm1egvs73dd22eg` are both live on `77c2f9c9303ec1f3373c647810282f930a5b9cc4`. Render was manually deployed after the configured commit auto-deploy failed to advance. Its provider health-check path remains empty and must be set to `/health/live` in the dashboard. The Render-managed PostgreSQL inventory is empty; the exact external Neon branch/role mapping remains unverified. Historical service inventory and earlier deployment snapshots are retained in [the deployment audit](docs/production-deployment.md).

**Release verification:** the exact-main checks for `77c2f9c` completed successfully. `/health/ready` intentionally remains HTTP 503 while institutional production gates are unverified. Keep readiness fail-closed; configure host liveness against `/health/live`, never `/health/ready`. The public service remains synthetic-only.

**Database and research boundary:** the prior Neon audit recorded demo/staging branches and a 600-donor synthetic staging fixture, but the exact Render-to-Neon connection mapping remains unverified. Do not infer it from project names. The public app remains synthetic-only. Private/controlled participant data, clinical use and production readiness remain blocked pending verified institutional identity, consent authority, tenant isolation, durable storage/backup/restore, monitoring, external audit anchoring and independent review.

GenomeGuard is a research prototype for governing access to genomic datasets. It evaluates research requests against consent-inspired policy rules, estimates disclosure risk, applies output transformations, monitors suspicious query patterns, and records decisions in a tamper-evident audit chain. Offline advisory agents use deterministic templates and a bounded rules planner to explain evidence for reviewers; no hosted AI provider or API key is used, and deterministic application code remains responsible for access decisions.

> **Research prototype — not for clinical or production use.** The currently hosted public service is a synthetic-only demonstration. The separate real-public-genotype research image is defined in the repository but is not yet deployed as a separately accepted research service. Any public-release policy mapping is not participant-specific consent, and requester API keys are not verified institutional identities. The service has not undergone independent security, privacy, clinical, or legal review. It must not be used for private participant data or clinical decisions.

## What it does

- **Request governance:** evaluates a request against purpose and consent-like policy rules and returns a reasoned decision.
- **Disclosure-risk assessment:** estimates risks from rare variants, uniqueness, membership signals, and potential exposure of relatives.
- **Output protection:** applies configured transformations to reduce disclosure risk and records the associated privacy-budget estimate.
- **Query-abuse monitoring:** detects selected probing and differencing patterns and can flag or freeze demo accounts.
- **Cumulative disclosure control:** keeps a durable record of what each requester (and its organization, assessed jointly) has actually been answered, and refuses a new request when individually permitted answers would combine to identify someone, naming the earlier approvals responsible. See [cumulative relational disclosure control](docs/cumulative-disclosure.md) and its [comparative evaluation](docs/cumulative-eval.md).
- **Self-expiring research permissions:** purpose-bound grants that lapse, cap granularity and privacy budget, pin to a dataset and consent-policy version, and can be revoked. A steward approval is itself perishable, so one that is never released lapses instead of waiting indefinitely to be cashed in, and revoking a grant withdraws approvals already granted but not yet released. See [self-expiring research permissions](docs/research-permissions.md).
- **Human review support:** provides a read-only steward copilot that gathers approved summaries and recommends next steps. It cannot grant access or change a decision.
- **Auditability:** records decisions and events in a hash-chained audit log with verification tooling.
- **Interoperability experiments:** includes a Beacon v2-style endpoint and export of synthetic FHIR R4 Consent resources for validation.
- **Research evaluation:** includes repeatable synthetic-data evaluations and optional workflows for public 1000 Genomes genotype data.
- **Research discovery:** searches live Europe PMC and NCBI PubMed publications, exposes Open Targets gene–disease evidence, retrieves ClinVar variant-level classifications, explores GWAS Catalog v2 associations, and searches MONDO, HPO, and Disease Ontology terms through EMBL-EBI OLS4 with user-controlled label/synonym query expansion. Source provenance and research exports are retained; these are research-discovery tools, not clinical decision support.

## Current scope

| Area | Current implementation | Important boundary |
| --- | --- | --- |
| Consent and requester identity | Public-release dataset policy mapping in hosted research mode; synthetic personas only in local demo mode | No participant-specific consent records in the public dataset, and no institutional identity provider |
| Genotype data | Public hosted deployment is configured as a synthetic-only demo; a separate public-cohort research image is defined but is not an accepted institutional service | Public dataset terms are not participant-specific consent or legal authorization |
| Privacy protections | Risk heuristics, transformations, and a simplified privacy-budget ledger | Not a formally audited differential-privacy implementation |
| Cumulative disclosure | Durable per-principal knowledge state over answered releases, assessed jointly across an organization, with derived explanations | Models an attacker solving the released linear system exactly; no external linkage data is modelled, and the fidelity term is a documented heuristic, not an epsilon |
| Research permissions | Purpose-bound grants with a mandatory expiry, scope and budget ceilings, version pinning, revocation that propagates to approvals awaiting release, and insert-only terms | An authorization record, not evidence of ethics approval or consent; expiry is wall-clock and cannot detect that a grant's justification lapsed early; revocation cannot recall what was already released |
| Cryptography | Encryption helpers and an educational Paillier aggregation path | Not independently audited and not a production cryptographic service |
| Federated analysis | Demonstration workflow | Not a hardened multi-organization deployment |
| Interoperability | Core Beacon-style response checks and synthetic FHIR R4 validation | Not full Beacon conformance or proof of legally valid consent |
| Research discovery | Europe PMC + PubMed publication retrieval and Open Targets target–disease evidence with provenance-aware exports | Provider retrieval order and Open Targets scores are not evidence-quality rankings, clinical validity, diagnosis, causality, or treatment advice. |
| Hosting and persistence | The first-party Python/Starlette API serves the frontend and all application routes; SQLite supports local development and PostgreSQL supports durable deployments | The current Render workspace has no managed PostgreSQL instance. Production still requires a dedicated durable database, backups, key custody, identity governance, and live acceptance. |

These boundaries are intentional and should remain visible in the interface and any exported results. See the [current hosted deployment and release blockers](docs/production-deployment.md), [literature discovery behavior](docs/research-discovery.md), and [Open Targets integration and evidence limitations](docs/open-targets-integration.md). The dated November 10 status and release-readiness records are historical snapshots, not the current deployment state.

## Backend and identity

GenomeGuard does not require Supabase, a hosted authentication provider, a browser publishable key, or a third-party Edge Function. The browser calls the same-origin Python API. Local development runs entirely on the machine; hosted deployments use the configured GenomeGuard API and a PostgreSQL database.

GenomeGuard supports two deliberately separate authentication modes:

- **Local/demo or compatibility mode:** researchers use individually provisioned `X-API-Key` credentials; the steward compatibility path uses `X-Admin-Key`; donor-facing demo workflows use a separate `X-Donor-Key`. Demo personas and credentials are available only when explicit demo mode is enabled.
- **Institutional mode:** set `GG_OIDC_REQUIRED=true` and `GG_TENANT_ISOLATION_REQUIRED=true`. The browser uses Authorization Code + PKCE S256; the API independently verifies the signed access-token JWT, issuer, audience, time claims, and allow-listed organization claim, then resolves an explicitly provisioned active issuer/subject/organization binding. Researcher, reviewer, steward, and global-administrator operations remain separated.

API keys are not institutional identity verification. A named requester record is not proof of affiliation, participant consent, or legal authorization. Institutional OIDC configuration and organization membership must be supplied and operated by the institution before controlled-data workflows are enabled.

The old Supabase migrations and Edge Function implementation are retained as historical migration artifacts only; they are not part of the runtime, build, or deployment path. Do not apply them as part of a new installation.

The public demo-account endpoints return synthetic requester and donor persona metadata only. They never return static requester, donor or administrator credentials. The browser obtains short-lived, process-local demo sessions that expire after 30 minutes; these are for the single-process synthetic demo only and are not an institutional identity system.

## Get started

Requirements: Python 3.11 or newer and the make utility.

```bash
git clone https://github.com/kaustubhdua/GenomeGuard.git
cd GenomeGuard
make setup
make seed
make run
```

Open http://127.0.0.1:8000 in your browser.

The default seed is for local demonstration only. Keep synthetic data enabled and do not import real participant records.

## Development checks

One command runs the whole gate -- lint, the full test suite, every evaluation, and both
end-to-end demonstrations -- and prints a single verdict:

```bash
make verify
```

It is deliberately loud about what it did **not** check. Three parts of the suite depend on
optional prerequisites and skip silently without them, so `make verify` names each one up front
and repeats anything skipped under a "Not verified" heading before the final result. A green run
over skipped coverage is the failure mode it exists to prevent: in this repository, silently
skipped tests have already hidden real bugs. Use `make verify ARGS=--quick` for lint and tests
only.

`make lint` covers both Python (ruff, over `backend` and `scripts`) and shell (shellcheck, over
`scripts/*.sh`). Install shellcheck with `apt-get install -y shellcheck`; without it the target
says plainly that the shell scripts were not checked rather than passing quietly.

The individual targets remain available:

```bash
make test
make lint
make eval-smoke
make demo
```

`make test` runs against SQLite. The tests for the **production** persistence layer -- PostgreSQL
schema migrations, append-only audit storage, and tenant row-level security -- skip unless
`GG_TEST_DATABASE_URL` points at a real PostgreSQL. For a disposable local cluster:

```bash
eval "$(scripts/pg_test_db.sh)"
make test-postgres
```

Unlike `make test`, that target **fails** rather than skipping when no database is configured,
which is deliberate: these tests covered the production backend and skipped so quietly that two of
them went stale for several commits without anything going red.

The browser checks (`make ui-smoke`) drive a real Chromium through Playwright, which is the
`browser` extra:

```bash
pip install -e ".[browser]"
playwright install chromium
```

On a machine or CI image that already ships a Chromium, point `CHROMIUM_PATH` at it instead of
downloading another:

```bash
CHROMIUM_PATH=/path/to/chromium make ui-smoke
```

That dependency was previously declared in no manifest, so these checks aborted on an unhelpful
`ModuleNotFoundError` in any fresh checkout; they now report what to install and exit 2.

The CI workflows also exercise API behavior, evaluation scenarios, browser routes, responsive layouts, accessibility checks, and selected interoperability/security validations. Results belong to the exact commit and workflow that produced them; a passing CI run does not establish that a hosted deployment is working.

For optional public-genotype research evaluation, see [Real-data evaluation](docs/real-data.md). Review the data source, cohort build settings, and provenance before running it.

For the current hosted API, Render deployment, persistence, and release blockers, see the [hosted deployment record](docs/production-deployment.md). Older live-readiness and production-readiness audits are historical evidence and may describe superseded commits.

For the dataset source review, provenance ledger, and safe import acceptance criteria, see [Genomic dataset provenance and import gate](docs/genomic-dataset-provenance-import-gate.md).

For the normalized VCF importer, provenance checks, local QC CLI, steward-only temporary VCF upload, and report privacy boundaries, see [Real VCF import pipeline](docs/real-vcf-import.md). Local JSON preview does not upload the report; the VCF upload sends genomic bytes to the configured GenomeGuard server and must only be used with a trusted deployment. Neither QC path approves imports. For server-verified organization membership, human review, and consent-ledger limitations, see [Organization authorization and review](docs/organization-authorization-and-review.md).

For the curated public-source discovery index and its release-specific reuse-review boundaries, see [Public genomic source discovery](docs/public-genomic-source-discovery.md). Listing a source does not approve reuse, import data, or establish participant-specific consent.

## Architecture

The service applies a deterministic request pipeline: request validation, policy checks, risk assessment, output transformation, anomaly monitoring, decision handling, and audit recording. Advisory agents receive sanitized summaries rather than raw genotypes and do not have authority to approve, deny, freeze, or release data.

- [Cumulative relational disclosure control](docs/cumulative-disclosure.md)
- [Self-expiring research permissions](docs/research-permissions.md)
- [Synthetic genetic twin](docs/synthetic-twin.md) — a stand-in for the record-level access the system never grants, with its utility cost and residual risk measured (`make eval-twin`)
- [Attack simulator](docs/attack-simulator.md) — what a requester could work out from what has already been answered: identity, relationships, carrier status, cohort membership and attributes nobody asked for
- [Relationship uncertainty](docs/relationship-uncertainty.md) — why a family privacy bound belongs on the tail of realised DNA sharing rather than on the pedigree average, and why parent/child is the one exact case
- [Access-control strategies compared](docs/evaluation-arms.md) — role-based access control, per-query checks, the window monitor and the cumulative firewall on one workload, measured for leakage, false positives, utility, latency and scalability (`make eval-arms`)
- [Three-minute demo script](docs/demo-script.md), including the two-institution relational walkthrough (`make demo-relational`)
- [Research discovery and literature-search boundaries](docs/research-discovery.md)
- [Open Targets gene–disease evidence integration](docs/open-targets-integration.md)
- [Architecture](docs/architecture.md)
- [API reference](docs/api.md)
- [Configuration](docs/configuration.md)
- [Consent policy](docs/consent-policy.md)
- [Threat model](docs/threat-model.md)
- [Verification and test coverage](docs/verification.md)
- [Evaluation results](docs/eval-results.md)
- [Scalability notes](docs/scalability.md)
- [Application walkthrough](docs/walkthrough.md)
- [Three-minute demo script](docs/demo-script.md)
- [Real-data evaluation and provenance](docs/real-data.md)
- [Real cohort ingestion and consent requirements](docs/real-cohort-consent.md)
- [Hosted deployment and operational limitations](docs/production-deployment.md)
- [PostgreSQL operations, backups, and recovery](docs/postgresql-operations.md)
- [Release readiness and database validation evidence](docs/release-readiness-2026-11-10.md)
- [Five-minute hackathon demo and submission guide](docs/hackathon-demo-guide.md)
- [Evidence-based completion audit (26 October 2026)](docs/completion-audit-2026-10-26.md)
- [Production assurance implementation status](docs/production-assurance-implementation-2026-10-26.md)
- [OWASP ASVS verification register](docs/asvs-verification.md)
- [Incident response and recovery runbooks](docs/incident-response.md)
- [Supabase-free deployment](docs/supabase-free-deployment.md)

## Security and privacy

Please read [SECURITY.md](SECURITY.md) and the [threat model](docs/threat-model.md) before experimenting. Do not submit secrets, personal information, participant identifiers, or private genomic data through public issues. Report suspected vulnerabilities privately using the process described in SECURITY.md.

## Contributing

Bug reports, focused improvements, tests, and documentation corrections are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md). Changes should preserve provenance labels, avoid overstating privacy or interoperability guarantees, and include tests for changed behavior.

## License

Copyright (c) 2026 Kaustubh Dua. All rights reserved. The source is visible for evaluation only; copying, redistribution, derivative works and commercial use need written permission. See [LICENSE](LICENSE).
