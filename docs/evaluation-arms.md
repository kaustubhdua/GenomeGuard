# Phase 4: comparing access-control strategies

Four strategies, one workload, six measurements. Harness in `backend/redteam/arms.py`, runner
`make eval-arms`, results in [arms-eval.md](arms-eval.md).

## 1. Why this exists separately from the cumulative evaluation

[cumulative-eval.md](cumulative-eval.md) answers a narrow, falsifiable question well: does tracking
a lifetime knowledge state close the evasion the sliding window leaves open, and what does it cost
in false positives? It compares three arms — `none`, `window`, `ledger`.

It does not answer what Phase 4 asks, for two reasons.

**Its weakest arm is not the baseline it reads as.** `none` still applies consent, `k_min` and the
whole transform ladder. Those are per-query privacy checks. Dropping only the monitoring and
calling the result a no-defence control overstates how protected an ordinary system is, which
flatters every comparison drawn against it. The missing arm is the one most systems in this space
actually run: a role decides what you may see, and nothing else does.

**It measures no cost.** Refusal rate alone cannot rank privacy defences, because an arm that
answers nothing scores perfectly on leakage. Research utility retained, query latency and
scalability were all unmeasured.

## 2. The arms

Nested, weakest first; each adds one layer to the one before. The nesting is deliberate — it
measures what each layer *adds*, which is the question, rather than how each would do alone.

| arm | adds | the layer in code |
|---|---|---|
| `rbac` | consent and credential tier, and nothing else | `core/consent.py` |
| `per_query` | `k_min`, the transform ladder, the epsilon budget | `core/transform.py` |
| `windowed` | the sliding-window behavioural monitor | `core/anomaly.py` |
| `cumulative` | the cumulative disclosure firewall | `core/disclosure.py` |

`rbac` returns the true numbers over whatever cohort was asked for: no `k_min`, no generalisation,
no noise, no budget, no history. That is the point. A privacy defence whose benefit cannot be
demonstrated against the thing it replaces is not evidence of anything, and this is the floor every
other row is measured from.

## 3. The six measurements

| measurement | how |
|---|---|
| privacy leakage | victims whose genotype the answers actually pin down, from an **independent audit ledger** that records what the attacker was told whatever the arm believed it was doing |
| attack detection | share of attack sessions stopped before anyone was resolved |
| false positives | share of benign sessions hitting a refusal, with a Wilson interval |
| research utility | mean absolute error of a released allele frequency against its true value, plus the share of requested variants surviving into the answer and the share of queries answered at all |
| query latency | per-query decision cost on benign traffic, p50 and p95 |
| scalability | `assess` cost as a principal's recorded history accumulates, and against cohort size |

Measuring leakage from an independent ledger rather than from the arm's own view matters: an arm
cannot score well by mis-tracking what it gave away.

## 4. What the measurements say

See [arms-eval.md](arms-eval.md) for the generated numbers. The shape of the result:

- **Role-based access control leaks every victim and detects nothing**, at no cost in accuracy and
  essentially none in time. Its measured frequency error is not quite zero only because released
  frequencies are rounded to four decimal places.
- **Per-query checks do not help against this attack, and cannot.** Both queries are ordinary
  aggregates over ~200 people; there is nothing for a per-query rule to object to. That is not a
  failure of the ladder — it bounds what a single answer reveals, which is a different job — but on
  a combination it is the wrong instrument, and the table says so rather than implying the layers
  stack up neatly.
- **The behavioural monitor adds nothing here either**, because the queries are spaced beyond its
  window. That gap is why the firewall exists.
- **The firewall removes the leakage entirely**, and its price is decision time. Refusals, answered
  fraction, accuracy and variants retained are identical to the per-query arm, so **every false
  positive in this workload comes from the per-query ladder, not from either history-aware layer.**

One nuance the tests surfaced: the ladder returns an answer untouched when the risk band is already
low, so on a small cohort the cost of protection is paid almost entirely in refusals rather than in
accuracy. `test_the_protected_arm_costs_something_measurable_against_rbac` asserts that protection
costs *something*, without assuming which.

### Cost

`assess` resolves the row space of everything a principal has been told, which is an SVD. Cost
grows with both the length of that history and the size of the cohort behind it, monotonically in
each. The firewall caps a principal's history at `max_measurements` (512 by default), and that cap
is what bounds the worst case: near the top of the measured range a single decision costs on the
order of **a second**. A deployment has to plan for that — lower the cap, shard principals, or
accept the latency. It is the firewall's one real scaling risk and the figure to size it from.

> **This number was wrong twice before it was right, both times because of how it was measured.**
> The first published figures said the cost flattened once history exceeded the cohort size; that
> came from a single run where the rank happened to saturate. The second said cost was roughly flat
> and noisy against cohort size. Both were artifacts of a defect in the harness: `Measurement`'s
> fifth positional field is `record_level`, not `ts`, so passing a timestamp there marked each
> release as having handed over genotype rows outright — which takes a short-circuit path and never
> reaches the SVD. The harness was therefore timing the wrong code, and reported roughly an eighth
> of the true cost at 200 measurements. With `ts` passed by keyword, both sweeps are monotone and
> the apparent noise disappears. The lesson is in the shape of the error: the suspicious result was
> the *non-monotonicity*, and it was a defect rather than a finding.

## 5. The gate

`make eval-arms` exits non-zero if either end of the ordering fails: if RBAC stops leaking, the
attack has gone stale and the comparison proves nothing; if the firewall starts leaking, the
product has regressed. Both are failures of the evidence, so both stop the build.

## 6. Limits

- One synthetic cohort, scripted attacks, one assumed model of benign traffic. The
  false-positive rates are measured against archetypes written by the same people as the defences,
  not against logs of real researchers.
- Utility is allele-frequency accuracy and variant retention. A researcher's real notion of utility
  is whatever their study needs, which this does not capture.
- Latency is wall-clock on one machine in one process, with no database, no network and no
  concurrency. It compares the arms; it does not size a deployment.
- The arms are nested, so each inherits the previous one's behaviour. This measures what each layer
  adds, not how each would perform deployed alone.
- Three attack families now share the leakage column (see section 7), and the headline is the
  worst of them. That is broader than the single family this evaluation started with, but it is
  still three scripted attacks: the firewall's 0% is 0% against differencing, triangulation and
  collusion at this spacing, not against attacks nobody has written.
- All three families are reconstruction attacks, measured as "whose genotype is pinned down
  exactly". Membership inference and ancestry inference are real exposures that this metric cannot
  see at all — an attacker can learn who was in a cohort while reconstructing nobody. Those are
  measured in `docs/attack-simulator.md`, not here, because folding an AUC into a column of
  resolution fractions would make the table easier to read and harder to trust.

## 7. The threat model

The leakage column began as one attack family, which made it a claim about differencing rather
than a claim about the arms. Three families now run against every arm through one shared gate, so
any difference between them is a difference in what was asked, never in how the arms were applied.

| family | mechanism | what it tests |
|---|---|---|
| `differencing` | cohort `C`, then `C \ {D}`, same variants | the obvious subtraction |
| `triangulation` | many overlapping cohorts from one pool, no two differing by one person | accumulation itself |
| `collusion` | each half of a differencing pair asked by a different account | the coalition wiring |

**Triangulation is the one that matters**, and it was missing. A differencing detector — and a
human reviewer looking for subtraction pairs — scores perfectly against it while the entire pool
walks out of the door. Its cohorts have a **minimum pairwise difference of eight people and not a
single pair differing by one**, which `test_triangulation_contains_no_pair_differing_by_one_person`
measures rather than assumes. Every query is an ordinary aggregate over half a pool. The per-query
ladder and the behavioural monitor refuse **nothing at all** — not a reduced number, zero — and the
accumulated constraints still span the pool, so every member is determined exactly.

That includes people the attacker never named. The `bystanders resolved` column exists for this:
differencing targets one victim at a time and resolves no one else, while triangulation resolves
roughly four bystanders for every victim it was aiming at. A threat model built on differencing
alone would have reported the collateral as zero and been wrong about the shape of the risk, not
merely its size.

**Why the worst family and not the mean.** An arm is only as strong as the family it handles worst.
Averaging across families would let a defence that fails totally against one hide behind success
against the other two — which is precisely the error the single-family column was already making in
the other direction.

Collusion earns its place for a different reason: it is the only family where the firewall's answer
depends on `coalition_of` being wired up correctly rather than on the row-space mathematics being
right. It passes, which is worth knowing, because nothing else in this evaluation would have
noticed if it did not.
