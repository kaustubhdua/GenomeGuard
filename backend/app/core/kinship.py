"""Relationship uncertainty: how much genome two relatives ACTUALLY share.

`data/pedigree.py` computes expected sharing from the tree -- 1/2 for a parent, 1/8 for a first
cousin -- and says plainly in its own docstring that these are expected *averages*, that real
sharing varies, and that a third cousin may share nothing detectable. Everything downstream then
used the average as though it were the quantity, which is the gap this module closes.

**Why this makes the system more conservative, not less.** The obvious reading of "model the
uncertainty" is that estimates become softer. For a privacy bound the opposite is true. Sharing
varies around its expectation in both directions, and the relatives who matter are the ones who
share MORE than expected. Reporting the average systematically understates the risk to exactly
the people least protected by it. So the band's upper quantile is the privacy-relevant figure and
the expectation is reported beside it, never instead of it.

The effect is largest where it is least expected. For a third cousin the expectation is 0.78% and
the 95th percentile is around three times that, because the distribution is strongly right-skewed
once the mean approaches zero. Distant relatives are both the most numerous in a pedigree and the
ones whose tail risk the average hides best.

**The model.** Realised sharing is taken as Beta with mean equal to the pedigree's expected
fraction and a single concentration parameter standing in for the number of effectively
independent segments the genome recombines into. One parameter, calibrated once against the
measured standard deviation for full siblings, then checked against the published figures for
half siblings and cousins -- see `test_kinship.py`, which fails if the calibration drifts.

It is an approximation and is documented as one. It is not a forecast about any real pair of
people, and nothing here asserts that a particular relative shares a particular amount.

**Parent and child are exact.** A parent transmits one chromosome of each pair, so a child
inherits exactly half the parent's autosomal genome: no sampling, no variance, no band. Treating
that pair like full siblings -- same expectation, very different certainty -- would invent
uncertainty where there is none. It is the one relationship this module reports as certain.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Effective number of independently segregating segments. Calibrated so that full siblings get a
# standard deviation of realised sharing of 0.036, the measured value; var = mu(1-mu)/(nu+1), so
# 0.036^2 = 0.25/(nu+1) gives nu ~= 192. Checked against half siblings and cousins in the tests.
MENDELIAN_SEGMENTS = 192.0

# The quantile reported as the privacy-relevant upper bound.
DEFAULT_QUANTILE = 0.95

# A parent transmits exactly half their autosomal genome. This is the only relationship with no
# Mendelian sampling: a grandparent's contribution is already a recombined mosaic and does vary.
CERTAIN_RELATIONS = frozenset({"parent", "child"})


@dataclass(frozen=True)
class SharingBand:
    """What two relatives of a recorded relationship might actually share.

    `expected` is the pedigree's average, `upper` the quantile a privacy bound should use, and
    `certain` marks the parent/child case where the two coincide because there is nothing to vary.
    """

    relation: str
    expected: float
    sd: float
    upper: float
    quantile: float
    certain: bool

    def to_json(self) -> dict:
        return {
            "relation": self.relation,
            "expected_shared": round(self.expected, 5),
            "sd": round(self.sd, 5),
            "upper_shared": round(self.upper, 5),
            "quantile": self.quantile,
            "certain": self.certain,
        }


# --------------------------------------------------------------- regularised incomplete beta
def _betacf(a: float, b: float, x: float, iterations: int = 300) -> float:
    """Continued fraction for the incomplete beta function (Lentz's method)."""
    tiny = 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, iterations + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-16:
            break
    return h


def beta_cdf(x: float, a: float, b: float) -> float:
    """Regularised incomplete beta I_x(a, b): P(X <= x) for X ~ Beta(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def beta_quantile(q: float, a: float, b: float, tol: float = 1e-12) -> float:
    """Inverse CDF by bisection.

    Deterministic on purpose: a privacy bound that moved with a random seed could not be audited,
    and sampling would need a seed carried through every call that produces one.
    """
    if not 0.0 < q < 1.0:
        raise ValueError("quantile must be strictly between 0 and 1")
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
        if hi - lo < tol:
            break
    return 0.5 * (lo + hi)


# --------------------------------------------------------------------------------- the band
def sharing_band(
    relation: str,
    expected: float,
    quantile: float = DEFAULT_QUANTILE,
    segments: float = MENDELIAN_SEGMENTS,
) -> SharingBand:
    """The realised-sharing band for one recorded relationship.

    `expected` is the pedigree's expected fraction. The returned `upper` is what a privacy bound
    should use; `expected` is kept so a steward can see how far apart the two are, which for a
    distant relative is most of the point.
    """
    rel = (relation or "").strip().lower()
    mu = float(expected)
    if not 0.0 <= mu <= 1.0:
        raise ValueError("expected sharing must be a fraction between 0 and 1")

    # Exact relationships, and the degenerate ends, have no band to compute. The parent case is
    # checked against its sharing fraction as well as its name: a parent/child pair shares exactly
    # one half, and an edge labelled "parent" carrying anything else is not the relationship this
    # exemption is about, so it gets the band rather than a silent claim of certainty.
    certain_relation = rel in CERTAIN_RELATIONS and abs(mu - 0.5) < 1e-9
    if certain_relation or mu <= 0.0 or mu >= 1.0:
        return SharingBand(relation=relation, expected=mu, sd=0.0, upper=mu,
                           quantile=quantile, certain=True)

    a = mu * segments
    b = (1.0 - mu) * segments
    sd = math.sqrt(mu * (1.0 - mu) / (segments + 1.0))
    upper = beta_quantile(quantile, a, b)
    # The bound must never sit below the expectation it is widening, whatever the arithmetic.
    return SharingBand(relation=relation, expected=mu, sd=sd, upper=max(upper, mu),
                       quantile=quantile, certain=False)


def sharing_sd(expected: float, segments: float = MENDELIAN_SEGMENTS) -> float:
    """Standard deviation of realised sharing under the same model. Exposed for the calibration
    tests, which check it against published values rather than against this module's own output."""
    mu = float(expected)
    if mu <= 0.0 or mu >= 1.0:
        return 0.0
    return math.sqrt(mu * (1.0 - mu) / (segments + 1.0))


__all__ = [
    "CERTAIN_RELATIONS",
    "DEFAULT_QUANTILE",
    "MENDELIAN_SEGMENTS",
    "SharingBand",
    "beta_cdf",
    "beta_quantile",
    "sharing_band",
    "sharing_sd",
]
