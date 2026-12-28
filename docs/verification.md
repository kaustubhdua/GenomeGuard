# Verification evidence

Read every result with its exact commit and workflow run. A passing workflow proves only the checks it ran; it does not establish production genomic-data governance readiness.

Last audit: 26 October 2026.

## Current deployed research instance

- Public URL: https://genomeguard.onrender.com
- Render service: `srv-dbev1ka9lscs738813t0`
- Deployed application commit: `a9aed73c4c0ffad632b892eb98eee294a4e9d751`
- Render deployment: `dep-dbfiug0u01pc73beus5g`, reported `live` on 26 October 2026
- Mode: non-demo research mode, built from public 1000 Genomes / IGSR chromosome 22 genotype calls (600 samples × 3,000 variants)
- Source and policy provenance: hashed public source and versioned dataset-level public-release policy mapping; not participant-specific consent
- Current production caveat: no GenomeGuard PostgreSQL instance and no `GG_DATABASE_URL`; Render service is on the free plan with an ephemeral filesystem.

The Render provider reports the deployed commit as live. The web verification client used for this audit could not fetch the public site or health endpoints, so current end-to-end live runtime behavior is **not independently verified in this audit**. Repeat the live scripts from a network-enabled runner against the exact deployed commit before relying on runtime claims.

## Repository CI and automated tests

The GitHub Actions CI workflow includes:
- Python lint and backend test suite;
- PostgreSQL integration tests against an ephemeral PostgreSQL 16 service in CI;
- evaluation smoke tests and full evaluation;
- local demo checks;
- JavaScript syntax checks and Python compile checks;
- Playwright browser smoke checks across all UI routes;
- light/dark theme and narrow viewport checks;
- axe-core automated accessibility checks, keyboard paths, mobile navigation, reduced-motion behavior, and guided tour checks;
- screenshot artifacts for visual review.

The CI job completed successfully for PR #34's tested commit `c9c7eac6ea1e019f66f6142ca5896878b785c467` in run [#40263212372](https://github.com/kaustubhdua/GenomeGuard/actions/runs/40263212372). PR #36 added route-driven authorization matrix tests and mobile drawer keyboard access; its PR description records test, lint, and browser smoke success. The merge commit is `a9aed73c4c0ffad632b892eb98eee294a4e9d751`.

These checks are valuable regression evidence but do not prove the live service has durable storage, institutional identity, external audit anchoring, or an approved consent authority. PostgreSQL integration in CI uses a temporary test database; it does not provision production infrastructure.

## Authorization and API boundary

PR #36 added an authorization matrix driven by the route catalog. Tests exercise admin, requester, and donor route refusal behavior for missing, invalid, or wrong-owner credentials, plus cross-requester action boundaries. This is regression coverage, not an independent penetration test or proof of institutional identity. The hosted service uses provisioned API keys, not institutional OIDC/SSO or verified organization identity.

## Data and policy provenance

The hosted cohort uses real public 1000 Genomes / IGSR genotype calls. Its policy is a documented dataset-level mapping of published public-release terms. It does **not** fabricate participant-specific consent records. It does not establish permission for private or controlled-access cohorts or legal approval for a specific downstream use.

Local demo and test paths use synthetic fixtures intentionally. Synthetic FHIR R4 Consent resources and synthetic evaluation cohorts are validation artifacts, not real consent or real participant data. Hosted mode disables synthetic demo workflows.

## Persistence, recovery, and readiness

The Render service runs on the free plan and has no configured persistent disk. SQLite is stored at `/data/genomeguard.sqlite3` on an ephemeral filesystem. Request and audit history must not be assumed to survive a restart, redeploy, spin-down, or instance replacement.

The PostgreSQL adapter foundation is merged, but the Render account has no GenomeGuard Postgres instance and `GG_DATABASE_URL` is not configured. Durable persistence is therefore not established. No production backup/restore drill has passed.

The `/health/ready` endpoint is intended to remain HTTP 503 / `ready: false` while mandatory production controls are absent. Render's actual service configuration reported an empty health-check path even though `render.yaml` declares `/health`; resolve this provider/configuration mismatch and verify behavior on the deployed service.

## Remaining production assurance

- Dedicated durable database and verified migrations/ownership/concurrency on the live service.
- Backup retention, isolated restore drill, and tested RPO/RTO.
- Institutional OIDC/SSO, verified organization membership, MFA, and revocation lifecycle.
- An authoritative participant consent/withdrawal source before any participant-level governance claim.
- Independently controlled append-only audit anchor and trusted timestamps.
- Independent security penetration test, privacy impact assessment, legal/ethics review, and cryptographic review.
- Manual screen-reader/assistive-technology testing.
- Operational monitoring, incident response, retention/deletion, secret rotation, and recurring recovery drills.
- Live end-to-end acceptance against the current deployment.

See [the completion audit](completion-audit-2026-10-26.md), [hosted deployment record](production-deployment.md), [threat model](threat-model.md), [real-data provenance](real-data.md), and [real cohort consent requirements](real-cohort-consent.md).

## Final verification statement

Current evidence supports describing GenomeGuard as a hosted **public-genotype research prototype** with automated regression coverage. It does not support describing the service as production-ready for private participant data, controlled-access genomic data, or clinical decisions. Keep readiness fail-closed until the controls above are implemented and verified.

## One command, and what it refuses to hide

`make verify` runs the whole gate -- lint, the full test suite, all four evaluations, both
end-to-end demonstrations, and the browser checks -- and prints one verdict. It exists because the
repository had twenty-five make targets and no answer to "does this actually work", which left
each reviewer to guess the set and the order.

It is built around one rule: **never report green over coverage that did not run.** Three parts of
the suite depend on optional prerequisites and skip silently without them. So the script names each
one before it starts, and repeats anything that skipped under a "Not verified" heading after the
result:

```
  postgresql         not configured -- production persistence tests will SKIP
                     get a disposable cluster: eval "$(scripts/pg_test_db.sh)"
...
Not verified
  26 test(s) skipped. Causes, in this environment:
    - PostgreSQL not configured: the production persistence layer was NOT tested.

All 2 stage(s) passed.
Green, but see 'Not verified' above.
```

That wording is not decoration. Silently skipped tests have hidden three real defects in this
repository, one of them a production bug in the migration path that reported success and applied
nothing (docs/postgresql-operations.md). A gate that prints "passed" without saying what it did not
look at reproduces exactly that failure.

### Two gaps this exercise found

**The browser checks could not run at all.** Five smoke scripts drive a real Chromium through
Playwright, and that dependency was declared in no manifest -- only, four separate times and with
no version bound, in CI workflow yaml. `make ui-smoke` therefore died on a bare
`ModuleNotFoundError` in any fresh checkout, so the user interface was never verifiable outside
CI. Playwright is now the `browser` extra, the four workflows install that extra instead of an
unpinned package, and the scripts share `scripts/_browser.py`, which reports what to install and
honours `CHROMIUM_PATH` for machines that already ship a browser.

**The lint gate skipped its own tooling.** `make lint` covered `backend` only, so `scripts/` --
the deployment, migration and smoke tooling -- had never been linted, and carried ten defects.
They were mechanical (nine exception chains, one import order) and are fixed; `make lint` now
covers both trees.

### And one the gate found in itself

The first version of this script ran `ruff check backend` directly instead of calling `make lint`.
When the make target was widened to cover `scripts/`, the gate did not follow: a deliberate syntax
error in `scripts/` produced `lint PASS` and `All 2 stage(s) passed`, exit 0. Two definitions of
the same check had drifted within a single commit -- the same shape of bug as the one-URL and
two-URL migration paths. It now calls `make lint`, and the failure was re-tested afterwards: the
same injected error yields `lint FAIL`, `1 of 2 stage(s) FAILED`, and a non-zero exit.

The lesson is cheap to state and apparently expensive to learn: a check that is defined twice is a
check that will eventually be wrong in one of the two places, and a gate nobody has watched fail is
not known to work.

## Verifying the verifier

Finding that bug by hand raised the obvious question: what checks the thing that checks everything?
Nothing did. Shell sits outside ruff's reach, so all three scripts -- the gate, the disposable
PostgreSQL cluster, and the encrypted backup and restore verification -- had never been subject to
any static check at all, while 193 Python files had.

Two things now cover them.

**shellcheck runs in `make lint`,** beside ruff, and CI installs it so the check is enforced rather
than incidental. Where it is missing the target says so in as many words -- "shellcheck is not
installed, so scripts/\*.sh were NOT checked" -- and `make verify` lists it with the other
prerequisites and repeats it under "Not verified". It found two issues, both informational and both
correct as written: a deliberate single-quoted command shown for the reader to type, now carrying a
documented `disable` directive, and an `ls` of a glob in `pg_test_db.sh`, now a `printf` over the
glob, which is better practice and behaves identically (the no-match case still leaves the pattern
literal, which the existing `-x` guard rejects).

**`backend/tests/test_verify_gate.py` tests the gate's contract,** and its central test is
structural: *every stage must delegate to a make target rather than restate its command.* That is
the shipped bug, encoded. Each guard was confirmed against the fault it is meant to catch, rather
than assumed:

| Fault reintroduced | Test that caught it |
| --- | --- |
| `run_stage "lint" .venv/bin/ruff check backend` | `test_every_stage_delegates_to_a_make_target` |
| `run_stage "lint" make linttt` | `test_every_target_the_gate_names_actually_exists` |
| an unquoted variable in a `[ -n $x ]` test | `test_every_shell_script_passes_shellcheck` |

Applying its own rule to itself found a second duplicate immediately: the tests stage ran
`pytest backend/tests -q` rather than `make test`. The two select the same tests today only because
`pyproject.toml` sets `testpaths`, and only one of them would have followed a change to the target.
It now calls `make test`.

CI is not asked to run `make verify` as well. It already runs every stage separately, with its own
timeouts and artifact handling; what was unverified was the gate script itself, and that is what
these tests cover. Duplicating the run would add half an hour and a second definition of the gate --
which is the mistake this whole section is about.

## The fresh-checkout claim, actually tested

Everything above asserts how the gate behaves "in a fresh checkout". That claim had never been
run, so it was: clone the pushed branch into an empty directory, `make setup`, then
`make verify ARGS=--quick`, with none of the optional prerequisites installed.

```
  postgresql         not configured -- production persistence tests will SKIP
                     get a disposable cluster: eval "$(scripts/pg_test_db.sh)"
  browser            absent -- browser checks will SKIP (pip install -e ".[browser]")
  shellcheck         installed
  ml extra           absent -- model tests will SKIP (pip install -e ".[ml]")

  lint                         PASS     0s
  tests                        PASS   114s
                               839 passed, 29 skipped

Not verified
  29 test(s) skipped. Causes, in this environment:
    - PostgreSQL not configured: the production persistence layer was NOT tested.
    - ml extra absent: the detector model tests were NOT run.

All 2 stage(s) passed.
Green, but see 'Not verified' above.
```

Three things this establishes that the usual run cannot. `make setup` and the documented first
commands work from nothing. Each absent prerequisite is detected and reported with the command that
fixes it. And the skip accounting is arithmetically right: 26 PostgreSQL tests plus 3 model tests
is the 29 reported, against 26 in a container where only PostgreSQL was missing -- so the count
tracks the causes rather than being a number printed beside them.

Worth stating plainly: a reviewer who clones this repository and runs `make verify` gets a green
result over roughly 3% of the suite unrun, and is told so twice, with both reasons and both
remedies. That is the intended behaviour. The alternative -- failing without PostgreSQL -- would
make the gate unusable as a first command, and `make test-postgres` already exists for the case
where skipping is not acceptable.
