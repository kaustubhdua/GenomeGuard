"""Relationship uncertainty: realised sharing, and the bound built on it.

Three groups. The Beta machinery is checked against closed forms, because a quantile that is
quietly wrong would move every relative's exposure and nothing else would notice. The calibration
is checked against published standard deviations of realised relatedness rather than against this
module's own output, so the single concentration parameter cannot drift unremarked. And the band
is checked for the property the whole thing exists for: the bound sits above the expectation, by
more the more distant the relationship, and parent/child is exempt because it does not vary.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from app.core.kinship import (
    MENDELIAN_SEGMENTS,
    beta_cdf,
    beta_quantile,
    sharing_band,
    sharing_sd,
)


# ------------------------------------------------------------------- the Beta machinery
@pytest.mark.parametrize(("x", "a", "b", "exact"), [
    (0.1, 1, 1, 0.1),      # Beta(1,1) is uniform
    (0.5, 1, 1, 0.5),
    (0.9, 1, 1, 0.9),
    (0.5, 2, 1, 0.25),     # CDF = x^2
    (0.5, 1, 2, 0.75),     # CDF = 1 - (1-x)^2
    (0.5, 5, 5, 0.5),      # symmetric
    (0.25, 3, 1, 0.015625),
])
def test_the_beta_cdf_matches_its_closed_forms(x, a, b, exact):
    assert beta_cdf(x, a, b) == pytest.approx(exact, abs=1e-12)


def test_the_cdf_is_bounded_and_monotone():
    xs = np.linspace(0.001, 0.999, 200)
    vals = [beta_cdf(float(x), 1.5, 190.5) for x in xs]
    assert all(0.0 <= v <= 1.0 for v in vals)
    assert all(b >= a for a, b in zip(vals, vals[1:], strict=False))
    assert beta_cdf(0.0, 2, 3) == 0.0
    assert beta_cdf(1.0, 2, 3) == 1.0


@pytest.mark.parametrize(("a", "b", "q"), [
    (2, 5, 0.95), (1.5, 190.5, 0.95), (96.0, 96.0, 0.5), (0.5, 0.5, 0.25), (24.0, 168.0, 0.99),
])
def test_the_quantile_inverts_the_cdf(a, b, q):
    assert beta_cdf(beta_quantile(q, a, b), a, b) == pytest.approx(q, abs=1e-9)


def test_the_quantile_agrees_with_sampling():
    """Closed form is the implementation; sampling is the independent check. A privacy bound is
    computed deterministically so that it can be audited, not sampled."""
    rng = np.random.default_rng(7)
    for a, b in ((1.5, 190.5), (96.0, 96.0), (24.0, 168.0)):
        empirical = float(np.quantile(rng.beta(a, b, 400_000), 0.95))
        assert beta_quantile(0.95, a, b) == pytest.approx(empirical, abs=2e-3)


def test_a_quantile_outside_the_open_unit_interval_is_refused():
    for bad in (0.0, 1.0, -0.1, 1.5):
        with pytest.raises(ValueError, match="strictly between"):
            beta_quantile(bad, 2, 3)


# --------------------------------------------------------------------------- calibration
@pytest.mark.parametrize(("name", "phi", "published", "tol"), [
    # Measured standard deviations of realised relatedness. The concentration parameter is fitted
    # to full siblings, so that row is exact by construction and the others are the actual test:
    # one parameter has to reproduce the whole family to within a few tenths of a point.
    ("full siblings", 0.5, 0.036, 0.002),
    ("half siblings", 0.25, 0.026, 0.006),
    ("first cousins", 0.125, 0.026, 0.006),
    ("second cousins", 0.03125, 0.014, 0.003),
])
def test_the_model_reproduces_published_standard_deviations(name, phi, published, tol):
    assert sharing_sd(phi) == pytest.approx(published, abs=tol), name


def test_the_concentration_is_the_value_full_siblings_imply():
    """If someone changes MENDELIAN_SEGMENTS, this says what it has to satisfy rather than
    restating the number: var = mu(1-mu)/(nu+1) with the measured sibling SD of 0.036."""
    implied = 0.25 / (0.036 ** 2) - 1.0
    assert MENDELIAN_SEGMENTS == pytest.approx(implied, rel=0.02)


def test_the_standard_deviation_shrinks_as_the_relationship_gets_more_distant():
    sds = [sharing_sd(phi) for phi in (0.5, 0.25, 0.125, 0.0625, 0.03125, 0.0078)]
    assert sds == sorted(sds, reverse=True)


# --------------------------------------------------------------------------------- the band
def test_parent_and_child_are_exact():
    """A parent transmits one chromosome of each pair, so a child inherits exactly half: no
    sampling and no band. Inventing uncertainty here would be as wrong as ignoring it elsewhere."""
    band = sharing_band("parent", 0.5)
    assert band.certain
    assert band.sd == 0.0
    assert band.upper == band.expected == 0.5


def test_a_grandparent_is_not_exact_even_though_a_parent_is():
    """The contribution a grandparent makes is already a recombined mosaic, so it varies. Treating
    all lineal relationships as exact would be the obvious wrong simplification."""
    band = sharing_band("grandparent", 0.25)
    assert not band.certain
    assert band.sd > 0.0
    assert band.upper > band.expected


def test_an_edge_labelled_parent_that_does_not_share_a_half_gets_a_band():
    """The exemption is about the relationship, not the word. An edge labelled "parent" carrying
    some other fraction is not a parent/child pair, and must not inherit a claim of certainty."""
    band = sharing_band("parent", 0.25)
    assert not band.certain
    assert band.upper > band.expected


def test_the_bound_is_never_below_the_expectation_it_widens():
    for phi in (0.5, 0.25, 0.125, 0.0625, 0.03125, 0.0156, 0.0078, 0.001):
        band = sharing_band("cousin", phi)
        assert band.upper >= band.expected


def test_the_average_hides_the_tail_most_for_distant_relatives():
    """The result the module exists for. The gap between the expectation and the bound widens as
    the relationship gets more distant, so reporting the average understates the risk worst for
    the relatives a pedigree holds most of."""
    ratios = [sharing_band("r", phi).upper / phi
              for phi in (0.5, 0.25, 0.125, 0.0625, 0.03125, 0.0078)]
    assert ratios == sorted(ratios)
    assert ratios[0] < 1.2        # siblings: the average is nearly the whole story
    assert ratios[-1] > 2.0       # third cousins: it is not


def test_a_higher_quantile_gives_a_wider_bound():
    phi = 0.125
    bounds = [sharing_band("first cousin", phi, quantile=q).upper
              for q in (0.5, 0.8, 0.95, 0.99)]
    assert bounds == sorted(bounds)
    assert bounds[0] == pytest.approx(phi, abs=0.01)  # the median sits on the expectation


def test_the_band_round_trips_to_json_without_losing_either_figure():
    out = sharing_band("third cousin", 0.0078).to_json()
    assert out["expected_shared"] == pytest.approx(0.0078, abs=1e-5)
    assert out["upper_shared"] > out["expected_shared"]
    assert out["quantile"] == 0.95
    assert out["certain"] is False
    assert set(out) == {"relation", "expected_shared", "sd", "upper_shared", "quantile",
                        "certain"}


def test_degenerate_sharing_is_handled_rather_than_producing_a_nan():
    for phi in (0.0, 1.0):
        band = sharing_band("whatever", phi)
        assert band.certain and band.sd == 0.0
        assert not math.isnan(band.upper)
    with pytest.raises(ValueError, match="between 0 and 1"):
        sharing_band("whatever", 1.5)
