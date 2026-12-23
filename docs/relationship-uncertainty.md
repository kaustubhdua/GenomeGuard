# Relationship uncertainty

How much two relatives *actually* share, rather than how much they share on average. Model in
`backend/app/core/kinship.py`, applied in `DisclosureLedger.propagate` and in the family-exposure
graph.

## 1. The gap this closes

`data/pedigree.py` has always been honest about its own limits. Its docstring says:

> *"these are **expected averages**. Real sharing varies, especially for distant cousins (a third
> cousin may share nothing detectable). The exposure model built on top of this is a simulation,
> not a forecast about any real database."*

Everything downstream then used that average as though it were the quantity. A relative's modelled
exposure was `attenuation × φ × resolution`, with φ the pedigree's expectation. The disclaimer was
accurate and the code did nothing with it.

## 2. Why modelling uncertainty makes the system *more* conservative

The intuitive reading is that adding uncertainty softens an estimate. For a privacy bound the
opposite holds, and this is the whole point of the change.

Realised sharing varies around its expectation in **both** directions. The relatives who matter
are the ones who share *more* than expected — they are the ones least protected by a bound built
on the average. Reporting the expectation therefore understates the risk precisely where it is
highest. So the bound sits on the **upper quantile** (95th by default,
`DisclosureConfig.sharing_quantile`) and the expectation is reported beside it, never instead.

**The effect is largest where it is least expected.** As the expected fraction approaches zero the
distribution becomes strongly right-skewed, so the gap between the average and the tail widens
with distance:

| relationship | expected | 95th percentile | ratio |
|---|---|---|---|
| parent / child | 0.5000 | 0.5000 | **1.00× — exact** |
| full sibling | 0.5000 | 0.5592 | 1.12× |
| grandparent, aunt/uncle, half-sibling | 0.2500 | 0.3027 | 1.21× |
| first cousin | 0.1250 | 0.1663 | 1.33× |
| first cousin once removed | 0.0625 | 0.0935 | 1.50× |
| second cousin | 0.0312 | 0.0543 | 1.74× |
| second cousin once removed | 0.0156 | 0.0326 | 2.09× |
| third cousin | 0.0078 | 0.0203 | **2.60×** |

Distant relatives are both the most numerous in a pedigree and the ones whose tail risk the
average hides best. Measured over 154 implicated relatives in the synthetic cohort, total modelled
sharing rises about **11%**.

## 3. Parent and child are exact

A parent transmits one chromosome of each pair, so a child inherits **exactly** half the parent's
autosomal genome. No sampling, no variance, no band. It is the only relationship reported as
certain, and treating all lineal relationships that way would be the obvious wrong simplification
— a grandparent's contribution is already a recombined mosaic and does vary.

The exemption is checked against the sharing fraction as well as the relationship name: an edge
labelled `parent` carrying anything other than 0.5 is not a parent/child pair and gets a band
rather than a silent claim of certainty.

## 4. The model, and its calibration

Realised sharing is taken as Beta with mean equal to the pedigree's expected fraction and a single
concentration parameter `MENDELIAN_SEGMENTS`, standing in for the number of effectively
independent segments the genome recombines into:

    var = μ(1−μ) / (ν+1)

ν is fitted **once**, to the measured standard deviation of realised relatedness for full siblings
(0.036), giving ν ≈ 192. It is then checked against published figures for other relationships that
it was *not* fitted to:

| relationship | model SD | published |
|---|---|---|
| full siblings | 0.0360 | 0.036 *(fitted)* |
| half siblings | 0.0312 | ≈ 0.026 |
| first cousins | 0.0238 | ≈ 0.026 |
| second cousins | 0.0125 | ≈ 0.014 |

One parameter reproducing the whole family to within a few tenths of a percentage point is the
claim, and `test_kinship.py` fails if the calibration drifts. `test_the_concentration_is_the_value_full_siblings_imply`
states the constraint rather than restating the number, so changing ν fails loudly.

The Beta CDF is the regularised incomplete beta (continued fraction) and the quantile is found by
bisection. Both are **deterministic on purpose**: a privacy bound that moved with a random seed
could not be audited. The tests check the CDF against closed forms, the quantile against the CDF,
and the quantile independently against numpy sampling.

## 5. Where it is applied

- **`DisclosureLedger.propagate`** multiplies by the band's upper quantile, and filters on the same
  quantity. Filtering on the average while bounding on the tail would drop exactly the relatives
  whose realised sharing is most likely to clear the threshold.
- **`SubjectExposure`** carries the whole band, so a steward sees both figures — the gap between
  them *is* the uncertainty.
- **The family-exposure graph** uses the band for the count and the per-pair figure, so the graph
  and the firewall cannot disagree. Its **degree** buckets stay on the expectation: that labels the
  structural relationship, and the base-2 log of a tail quantile is not a degree of anything.
- **The audience boundary is unchanged.** The requester-facing view carries counts only; the band
  appears in the steward view alone, and a test asserts `upper_shared` reaches neither the public
  nor the audit projection.

## 6. Limits

- **Misattributed parentage is not modelled.** A recorded relationship may simply be wrong — the
  classic case being non-paternity — and that is a second, independent source of uncertainty this
  module does not represent. No rate is invented for it, because there is none to justify on
  synthetic data.
- **One concentration parameter for every relationship.** The real variance depends on the
  recombination process in more detail than a single number captures. It is an approximation
  calibrated against published values, not a derivation.
- **Autosomal only.** Sex chromosomes and mitochondrial inheritance follow different rules and are
  not modelled anywhere in this system.
- **The band describes a distribution, not a person.** Nothing here asserts that a particular
  relative shares a particular amount, and no relative's genotype is ever asserted.
- On this synthetic pedigree the change raises modelled exposure but **flips no block decisions**,
  because the relationships that dominate the high end are parent/child pairs, which are exact.
  The honest claim is that the model is now conservative where it was optimistic, not that it
  changes an outcome here.
