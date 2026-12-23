# Cumulative relational disclosure control

> A relative's exposure is bounded on the upper quantile of what the pair might actually share, not on the pedigree's average: see [relationship-uncertainty.md](relationship-uncertainty.md).
>
> For the broader question -- not only whether a genotype can be reconstructed, but whether a relationship, a carrier status, cohort membership or an unasked-for attribute follows -- see [attack-simulator.md](attack-simulator.md).
>
> For how this compares against role-based access control and against per-query checks alone -- on one workload, measured for leakage, false positives, research utility, latency and scalability -- see [evaluation-arms.md](evaluation-arms.md). Note that the `none` arm of [cumulative-eval.md](cumulative-eval.md) is **not** an RBAC baseline: it still applies consent, k_min and the transform ladder.

> A worked end-to-end example of everything below — two consortium sites, a consent
> withdrawal between their two identical questions, and the refusal that follows — is in
> `app/demo_scenario.py`, served at `/demo/relational-scenario`, shown on the **Relational
> walkthrough** page and checked by `make demo-relational`.

How GenomeGuard decides what a requester could learn by combining answers it was already given,
and how that bears on people who never consented.

Code: [`backend/app/core/disclosure.py`](../backend/app/core/disclosure.py).
Measured results: [comparative evaluation](cumulative-eval.md).
Tests: `backend/tests/test_disclosure.py` (engine), `backend/tests/test_disclosure_service.py`
(product behaviour).

## 1. The gap this closes

Traditional access control asks whether a requester may see a dataset. Per-query privacy checks go
further and ask whether *this* answer is safe. Neither asks what the requester could work out by
putting several permitted answers together.

GenomeGuard already shipped a sliding-window anomaly monitor
([`app/core/anomaly.py`](../backend/app/core/anomaly.py)) which scores query rate, near-duplicates,
shrinking cohorts and pairwise cohort differencing. The project's own reproducible evaluation
recorded how far that gets, in `docs/eval-results.json` under `triangulation`:

| Gap between queries | Runs frozen | Smallest answered cohort |
| --- | --- | --- |
| 5 s – 120 s | 100% | 59 – 76 |
| 600 s | 0% | 64 |
| **1200 s** (past the 15-minute window) | **0%** | **22.5** |
| monitor switched off | 0% | 22.5 |

At a twenty-minute spacing the attacker reached exactly the same smallest cohort as with no monitor
at all. Four limits produced that, and each is structural rather than a tuning mistake:

1. **The window forgets.** Evidence older than fifteen minutes is gone, so patience defeats every
   detector.
2. **The state is volatile.** History lives in `AnomalyMonitor.events`, an in-memory deque. A
   restart erases it; only existing freezes are restored.
3. **Differencing is checked pairwise.** `_differencing` compares the new cohort with each earlier
   cohort one at a time. Three or more individually innocuous cohorts whose *combination* isolates
   someone pass, provided no single pair differs by less than `k_min`.
4. **It scores behaviour, not knowledge.** It asks "does this look like probing?", never "what does
   this requester now know, about whom?" — so it cannot answer either question a steward actually
   has: which earlier disclosures created the risk, and who is exposed.

## 2. What replaces it

Not another detector. A **knowledge state**: for each principal, a durable record of the
measurements it has actually been given.

Every answered aggregate query is a linear measurement. A count over cohort `C` at variant `v` is

```
sum_{d in C} g[d, v] = k        i.e.   <1_C, g[:, v]> = k
```

so what a principal knows about column `v` is the **row space** of the indicator vectors `1_C` of
every cohort it was answered for, restricted to the queries that covered `v`. Donor `D`'s genotype
at `v` is fully determined exactly when the unit vector `e_D` lies in that row space.

That is the general form of the differencing attack. Pairwise checking is only its two-query
special case.

The quantity tracked per (principal, donor) is therefore

```
resolution = || proj_rowspace(e_D) ||^2     in [0, 1]
```

`0` means the answers say nothing about that donor; `1` means they pin the genotype exactly;
between is partial constraint. It is computed for every donor at once from an orthonormal basis `Q`
of the row space, because the projection's squared norm is just a squared column norm:

```
|| proj(e_D) ||^2  =  || Q[:, D] ||^2
```

One SVD per distinct cohort signature, then a vectorised column-norm read for the whole cohort.
Worked example, two cohorts `{A,B,C}` and `{A,B}`:

```
col norms^2 = [0.5, 0.5, 1.0, 0.0]
                          ^ C is fully determined by the difference; A and B stay half-constrained;
                               D was never queried
```

This is exact linear algebra, not a heuristic score. It never forgets, so spacing queries gains the
attacker nothing; it generalises to combinations of any length; and because it is a property of the
accumulated answers rather than of observed behaviour, it can say *which* answers are responsible.

Record-level releases are handled separately: handing over a genotype row **is** the genotype, so
resolution is 1 for those donors at those variants.

## 3. Relatives who never consented

A genomic disclosure about one person is partly a disclosure about their relatives, who were never
asked. For a relative `R` of subject `D` expected to share a fraction `phi` of their genome:

```
exposure(R)  <=  attenuation * phi * resolution(D)
```

This is an **upper bound under a stated model**, using expected-average shared DNA taken from the
pedigree in [`app/data/pedigree.py`](../backend/app/data/pedigree.py) (0.5 parent/child/sibling,
0.25 grandparent/aunt/half-sibling, 0.125 first cousin, down to ~0.008 for third cousins).

Three constraints are deliberate:

* Propagation runs **only over relationships already recorded in the dataset's own pedigree**.
  No relative is inferred into existence and no relationship is guessed.
* No relative's genotype is ever asserted. The output is an exposure figure for governance, not a
  claim about anyone's DNA.
* It is a simulation, not a forecast. Real sharing varies, and a third cousin may share nothing
  detectable.

A person exposed this way is reported as `direct: false`, with the subject they were exposed
through, the recorded relation and the shared fraction, so a steward can see the inference rather
than being handed a verdict.

## 4. Coalitions

A principal is normally one requester. It can also be several, assessed jointly: the row spaces are
unioned before the check.

The service treats a requester's **organization** as its coalition
(`requesters.organization_id`), because colleagues at one institution can pool the answers they
were each given. Requesters with no organization are assessed **alone** rather than lumped
together, which would invent a coalition that is not there.

Measured effect: three institutions splitting one attack between them, 30 minutes to 2 hours apart,
are stopped in 85% of runs, against 0% for per-account window monitoring, which is blind to
coordination by construction.

## 5. Protection fidelity

A binned or noised answer does not pin a count exactly. Each measurement carries a `fidelity` in
`(0, 1]` — 1.0 for an exact count, lower after the transform ladder binned or noised it:

```
fidelity = 1 / (1 + sigma / min_carriers_high)
```

where `sigma` is the blur expressed in allele counts. It is monotone, bounded, reaches 0.5 when the
blur equals the carrier count the risk estimator already treats as identifying, and is auditable in
one line.

**It is a governance heuristic, not a privacy guarantee.** It is not an epsilon and it composes
nothing formally. The epsilon ledger in [`app/core/transform.py`](../backend/app/core/transform.py)
remains the (also simplified, also non-formal) budget accountant; fidelity is a separate, coarser
statement about how precisely an answer was given.

## 6. Where it sits in the pipeline

```
validate -> credential tier -> consent filter -> variants -> risk + transform ladder ->
anomaly monitor -> CUMULATIVE DISCLOSURE FIREWALL -> outcome -> release / hold / deny -> agents
```

The firewall decides nothing alone; `app/service.py` composes its verdict with the others, exactly
as it already composes consent, risk and the monitor:

| Firewall action | Outcome | Reason code |
| --- | --- | --- |
| `block` | `deny` | `cumulative_disclosure_block` |
| `generalize`, `delay` | `escalate` to a human | `cumulative_disclosure_review` |
| `allow` | pipeline continues unchanged | — |

There is deliberately no *delay* action. Deferring a request would imply the answer becomes safe
with the passage of time, and under this model it does not: the row space never decays, so a
delayed query is exactly as disclosive whenever it is finally answered. Hiding that behind a timer
would be the same mistake as the fifteen-minute window.

Two rules keep it fair:

* **Only answered releases are recorded.** A denied or held request teaches the requester nothing,
  so recording it would penalise them for a question they never got an answer to.
* **Judgement is marginal.** Only donors whose resolution actually *rises* count as crossings.
  Repeating a question leaves the row space unchanged and is explicitly allowed
  (`no_marginal_disclosure`). Comparing global maxima instead would wave every later release
  through once any single donor reached 1.0 — a bug this code had, now covered by a regression
  test.

## 7. Explaining a refusal

When the firewall blocks, it returns a **witness**: the smallest subset of earlier measurements
that, together with the candidate, resolves the affected donor. It is found by greedy minimisation
over the relevant history, so it is derived and minimal rather than narrated — the steward's answer
to "which earlier approvals created this risk".

### Who sees what

One assessment, three projections, because telling a requester *which* donors their queries resolve
would hand back the identification just refused, and naming a coalition partner's queries would
leak that partner's activity.

| View | Audience | Carries | Never carries |
| --- | --- | --- | --- |
| `to_public_json()` | the requester | action, reasons, counts affected | donor ids, relatives, resolutions, witness |
| `to_audit_json()` | hash-chained log, evidence packs | figures, witness (query references name queries, not people) | donor ids |
| `to_json()` | steward record (`private_json`, admin-only) | everything: donors, relatives, witness | — |

The existing suite polices this boundary and caught two real leaks in the first version of this
work: `relatives_exposed` reaching a researcher response, and `donor_id` reaching the audit log.

## 8. Durability and integrity

State lives in `disclosure_measurements` (SQLite schema; PostgreSQL
[migration 013](../backend/migrations/013_cumulative_disclosure_state.sql)) and is reloaded when the
service starts, so a restart does not hand a patient requester a clean slate.

The table is **append-only**: `UPDATE` and `TRUNCATE` are revoked from the runtime roles, deletion
is gated behind `gg.admin_access` under row-level security, and inserts require a tenant or
administrator context. The firewall is only sound if its own record cannot be quietly rewritten —
a principal able to edit history could erase the earlier disclosure that makes a new request
dangerous.

Rows hold cohort membership and released variant indices. They are governance metadata: **no allele
value is stored.**

## 9. Honest limits

* `resolution` models an attacker who solves the linear system exactly. Real attackers also use
  external linkage data — surname inference, public genealogy, auxiliary databases — none of which
  is modelled anywhere in GenomeGuard.
* `fidelity` is a hand-chosen monotone map, not a formal guarantee (§5).
* Kinship propagation uses expected averages and is a simulation (§3).
* State is per dataset. Cross-dataset composition is not modelled.
* The firewall does **not** reduce the smallest answered cohort in a pure nested-shrinking attack;
  `k_min` already bounds that. It measures individual identification, not cohort size. See the
  evaluation's section 2, which reports this against the firewall.
* False-positive rates are measured on *assumed* benign archetypes, not real researcher traffic.
  They must be re-measured on real logs before anyone relies on them.
* Synthetic data throughout. Nothing here establishes clinical or production readiness, and the
  boundaries in the [README](../README.md) apply unchanged.
