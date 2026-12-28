# Synthetic genetic twin

A stand-in cohort for the record-level access GenomeGuard never grants. Engine in
`backend/app/core/twin.py`, steward route `POST /twin`, measurements from `make eval-twin`
(written to [twin-eval.md](twin-eval.md)).

**The headline is a negative result, and it is stated first on purpose.** Across every setting
measured, no configuration of this generator family gives both useful data and membership
inference near chance. A twin that is private is not useful; a twin that is useful discloses who
was in the cohort it came from. The deliverable is the priced trade-off, not a safe setting.

## 1. Why it exists

`transform.run_ladder` downgrades every record-level request to counts, unconditionally:

```python
if cur.level == "record":  # unconditional: genotype rows are never returned by this system
```

That is the right default. It also leaves a real researcher with nothing when they need record-level
*structure* rather than any particular person's genome — developing a pipeline, sizing a study,
testing a method, debugging a model. Before this, GenomeGuard's answer to all of those was no.

The twin is the substitute, and the only route by which anything shaped like a genotype matrix
leaves the system.

## 2. What already existed, and what was missing

| Capability | Before | Now |
|---|---|---|
| Synthetic cohort generation | `app/data/synth.py` generates the fake "real" cohort the whole system runs on | unchanged — different job |
| Membership inference | `redteam/attacks.py`, against aggregate frequency releases | reused, pointed at a twin |
| Mann-Whitney AUC, Wilson intervals | `redteam/attacks.py` | reused |
| **Generating a twin of a given cohort** | — | `twin.build` |
| **Measuring what it costs** | — | `twin.utility` |
| **Measuring what it still leaks** | — | `twin.reidentification_risk`, `twin.membership_risk` |
| **Consent gating for twins** | — | `service.synthetic_twin` |
| **A trade-off curve** | — | `make eval-twin` |

`synth.py` and `twin.py` are easy to confuse and do unrelated things. `synth.py` invents a cohort
from nothing, to stand in for a database GenomeGuard does not have. `twin.py` derives a cohort
*from real participants*, which is exactly why it carries risk and why `synth.py` does not.

## 3. The two generators

The knob is `TwinConfig.mode`, chosen to span the trade-off rather than hide it.

**`marginal`** — each synthetic genotype is an independent Hardy-Weinberg draw from per-population
allele frequencies. Preserves frequencies and population structure; destroys linkage disequilibrium
entirely. With `epsilon` set, the only quantity taken from the real cohort is a Laplace-noised
frequency vector, and everything after is post-processing.

**`blocks`** — each record is assembled from contiguous variant blocks, each copied from a random
real donor of the same population. Preserves local LD. `block_size` is the knob, and at a block
size reaching the variant count every record is a verbatim copy of a real participant. Not
differentially private at any setting, and the code refuses `epsilon` for it rather than letting a
caller imply otherwise.

### What the epsilon covers

Stated in full by `TwinReport.dp_statement()`, and deliberately narrow: the guarantee is over the
per-population allele-frequency vector under add/remove-one-donor adjacency, and it **assumes each
donor's population label and the per-population cohort sizes are already public**, because the
generator uses both and the epsilon does not protect them. L1 sensitivity is `2V` — a donor moves
every variant's count by up to 2 — so the noise, and therefore the epsilon needed for any given
utility, grows with the number of variants released. That is why the useful epsilons in the table
below are large.

## 4. How it is measured

Generation and evaluation are one call (`build`), because a twin without its numbers is not a
deliverable. The source cohort is split; the twin is built from the training part only, and the
holdout is kept back. Both risk metrics are meaningless without it, so the split is not optional.

**Utility** — allele-frequency correlation and MAE; LD r² across a fixed sample of variant pairs;
and a train-on-synthetic, test-on-real population-classification task (TSTR). The last two are
reported against a **ceiling**, not against 1.0: r² estimated from a few hundred people is noisy,
so even a perfect generator scores well below 1, and the ceiling is what a bootstrap resample of
the real cohort reaches on the same pairs.

**Re-identification** — exact copies, plus the median distance from a synthetic record to its
nearest training donor against its nearest holdout donor. The comparison is the point: genomes of
one population resemble each other, so closeness to *some* real person means nothing; closeness to
the people it was *built from* is memorisation.

> This metric was wrong in its first version. The minimum over a larger candidate set is smaller
> for that reason alone, and the training cohort is normally the larger, so it reported
> memorisation for every generator including ones that provably cannot memorise. The sets are now
> subsampled to equal size and averaged over repeats. `test_distance_sets_are_compared_at_equal_size`
> guards it.

**Membership inference** — the same Sankararaman-style likelihood ratio `redteam/attacks.py` runs
against an aggregate release, pointed at frequencies estimated from the twin.

### The positive control

The sweep includes a generator rigged to copy whole real people, and `make eval-twin` **exits
non-zero if the metrics fail to catch it**. A clean report from metrics with no demonstrated
ability to detect a known breach is not evidence of anything, and this is the cheapest way to keep
that honest. It is also the first test in `test_twin.py`.

## 5. What the measurements say

From [twin-eval.md](twin-eval.md), 600 donors and 600 variants:

| generator | utility retained | exact copies | memorisation | membership AUC |
|---|---|---|---|---|
| marginal ε=1 | 0.00 | 0 | none | 0.52 |
| marginal ε=10 | 0.00 | 0 | none | 0.53 |
| marginal ε=100 | 0.47 | 0 | none | 0.66 |
| marginal ε=1000 | 0.97 | 0 | none | 0.82 |
| marginal, no noise | 1.00 | 0 | none | 0.85 |
| blocks 0.05× | 1.00 | 0 | none | 0.83 |
| blocks 0.25× | 1.00 | 0 | **strong** | 0.85 |
| blocks 0.5× | 1.00 | **3** | copied | 0.85 |
| blocks 1× (control) | 0.99 | **450** | copied | 0.85 |

Three things worth saying plainly:

1. **There is no good row.** Utility and membership AUC rise together. The honest reading is that
   at this cohort size a twin is a decision about how much disclosure is acceptable, not a way to
   avoid one.
2. **A marginal twin leaks membership about as much as publishing the allele frequencies does**,
   because that is essentially what it is. If you were not willing to publish the frequencies, the
   twin is not a way around that.
3. **Exact copies appear well before the control.** At a block size of half the variant count,
   3 records were already verbatim real people. Block resampling fails gradually and quietly, which
   is why exact copies are checked on every build and not only at the extreme.

### Risk scales with variants per donor

| donors | variants | variants/donor | membership AUC |
|---|---|---|---|
| 2400 | 200 | 0.083 | 0.60 |
| 600 | 50 | 0.083 | 0.64 |
| 1200 | 200 | 0.167 | 0.69 |
| 600 | 100 | 0.167 | 0.69 |
| 600 | 200 | 0.333 | 0.69 |
| 300 | 200 | 0.667 | 0.81 |
| 600 | 400 | 0.667 | 0.77 |
| 150 | 200 | 1.333 | 0.89 |
| 600 | 800 | 1.333 | 0.87 |

The rows are sorted by variants per donor, and the two ways of reaching a given ratio — fewer
donors, or more variants — land on nearly the same AUC each time (0.60/0.64, 0.69/0.69, 0.81/0.77,
0.89/0.87). The attacker's advantage tracks that one ratio rather than either count on its own,
which is more useful to a steward than either column would be alone. It is one generator on one
synthetic cohort, so it is a pattern worth using to set a default, not a law.

This is the classic Homer/Sankararaman behaviour. The actionable part: a steward wanting a
lower-risk twin has two levers — release fewer variants, or draw on a larger cohort — and over the
range measured both move risk further than tuning the generator does.

## 6. The product controls

`service.synthetic_twin` is steward-only (`POST /twin`, admin). It is not a requester-facing route:
the report names how closely the twin tracks real people, which is steward information.

- **Consent is checked at record level**, through the same `eligible_cohort` path a real request
  uses. A donor whose consent cannot authorise individual-level use — a dataset-level policy, for
  instance — is not in the cohort a twin is derived from. Note that the record-level eligible set is
  not a subset of the aggregate one: a donor carrying `NAGR` permits individual use while refusing
  aggregate use. `test_a_twin_is_built_only_from_donors_who_agreed_to_individual_level_use` pins it.
- **`k_min` applies**, so a twin cannot be derived from a handful of people.
- **A twin that reproduced someone is refused serialisation.** If any record is identical to a real
  genotype, the records are withheld outright rather than returned with a warning, because at that
  point the "synthetic" data is the real data. The response says how to get a usable one.
- **Generating a twin is audited** with its configuration, cohort size and measured risk — and with
  a donor count rather than donor ids.

### The page

`#/twin`, steward-only, under Steward Review. It exists to stop a steward reading "synthetic" as
"safe", so utility and risk are given equal weight side by side and the limits are on the page
rather than behind a link.

> The verdict banner originally took its colour from the memorisation grade alone, which put a
> green "no memorisation found" over a membership AUC of 0.87 — precisely the misreading the page
> is for. It now reads both signals, and a twin that discloses cohort membership is never shown as
> clear.

## 7. Limits

Every report carries its own `limits`, never empty, and no output calls a twin anonymous or safe —
`test_no_output_claims_the_twin_is_anonymous` checks every string a caller can reach.

- Two attackers: nearest-record matching and a likelihood-ratio membership test. An AUC near 0.5
  means these two found nothing, not that a third would. Notably **not** implemented: attribute
  inference, attacks using LD structure, and attacks using an auxiliary relative's genotype — the
  last being the one this system's own kinship model suggests would work.
- One synthetic cohort, one family structure, one generator family. A real cohort has population
  structure, relatedness and genotyping artefacts this one does not.
- The memorisation grades (`none`/`weak`/`strong`/`copied`) are a reporting convention for turning
  a continuous measurement into something a steward can act on. There is no value of the distance
  ratio at which a twin becomes safe to release.
- The twin's own release is not currently charged against the cumulative disclosure ledger. A twin
  is a release of information about the cohort and in principle belongs in the row space the
  firewall tracks; working out the right measurement for it is not done.
