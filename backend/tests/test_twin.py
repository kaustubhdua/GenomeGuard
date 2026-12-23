"""Tests for the synthetic genetic twin.

Two of these matter more than the rest. `test_a_twin_of_verbatim_copies_is_caught` is the positive
control: it builds the worst possible generator on purpose and fails if the risk metrics do not
notice, because metrics that cannot see a known failure are decoration. The group under "honesty"
holds the line the brief draws -- no output may call a twin anonymous or safe, and every report
must carry its limits.
"""

from __future__ import annotations

import numpy as np
import pytest

from app.core.twin import (
    TwinConfig,
    _auc,
    build,
    default_sweep,
    membership_risk,
    reidentification_risk,
    sweep,
)
from app.data.synth import generate

SMALL = dict(n_donors=160, n_variants=200, n_families=32, seed=7)


@pytest.fixture(scope="module")
def cohort():
    c = generate(**SMALL)
    return c.genotypes, [d["population"] for d in c.donors]


# --------------------------------------------------------------------------- the positive control
def test_a_twin_of_verbatim_copies_is_caught(cohort):
    """A block size at the variant count copies whole real people. If this passes silently the
    risk metrics are worthless, so it is the first thing checked."""
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="blocks", block_size=g.shape[1]), membership_trials=5)
    assert r.reidentification["exact_copies"] > 0
    assert r.reidentification["memorisation"] == "copied"
    assert r.reidentification["distance_ratio"] < 1.0
    assert any("verbatim" in line or "identical" in line for line in r.limits)
    assert any("Do not release this twin" in line for line in r.limits)


def test_a_generator_that_cannot_memorise_is_not_accused_of_it(cohort):
    """The mirror of the control. Marginal draws at a tight epsilon cannot reproduce an individual,
    and the distance test compares equal-sized sets precisely so it does not say otherwise."""
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="marginal", epsilon=1.0), membership_trials=5)
    assert r.reidentification["exact_copies"] == 0
    assert r.reidentification["memorisation"] == "none"


def test_distance_sets_are_compared_at_equal_size(cohort):
    """The training cohort is larger than the holdout, and a minimum over more candidates is
    smaller for that reason alone. Guarding the fix that made the ratio mean something."""
    g, _ = cohort
    synth = np.zeros((20, g.shape[1]), dtype=np.int8)
    out = reidentification_risk(synth, g[:120], g[120:150])
    assert out["compared_at_n"] == 30


# -------------------------------------------------------------------------------------- honesty
def test_no_output_claims_the_twin_is_anonymous(cohort):
    """The brief's hard rule. Checked over every string a caller can reach, for every mode."""
    g, pops = cohort
    forbidden = ("anonymous", "anonymised", "anonymized", "de-identified", "guaranteed safe",
                 "cannot be re-identified", "no risk", "risk-free")
    for cfg in (TwinConfig(mode="marginal", epsilon=1.0),
                TwinConfig(mode="marginal", epsilon=None),
                TwinConfig(mode="blocks", block_size=16)):
        r = build(g, pops, cfg, membership_trials=5)
        text = " ".join([*r.limits, r.dp_statement()]).lower()
        for word in forbidden:
            if word in text:
                # The only acceptable use is a denial, as in "is not anonymous".
                assert f"not {word}" in text, f"{cfg.mode} claims {word!r}: {text}"
        blob = str(r.to_json()).lower()
        assert "guaranteed safe" not in blob and "risk-free" not in blob


def test_every_report_carries_its_limits(cohort):
    g, pops = cohort
    for cfg in default_sweep(g.shape[1]):
        r = build(g, pops, cfg, membership_trials=3)
        assert len(r.limits) >= 2
        joined = " ".join(r.limits).lower()
        assert "not anonymous" in joined
        assert "attackers implemented here" in joined


def test_the_dp_statement_refuses_to_cover_block_resampling(cohort):
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="blocks", block_size=16), membership_trials=3)
    assert r.dp_statement().startswith("Not differentially private")
    unnoised = build(g, pops, TwinConfig(mode="marginal", epsilon=None), membership_trials=3)
    assert unnoised.dp_statement().startswith("Not differentially private")


def test_the_dp_statement_names_what_epsilon_does_not_cover(cohort):
    """An epsilon that silently excludes the population labels and cohort sizes would be a claim
    bigger than the mechanism. The statement has to say so."""
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="marginal", epsilon=2.0), membership_trials=3)
    s = r.dp_statement()
    assert "epsilon=2" in s
    assert "population label" in s and "not themselves protected" in s


def test_epsilon_is_refused_for_a_generator_it_cannot_apply_to():
    with pytest.raises(ValueError, match="marginal generator only"):
        TwinConfig(mode="blocks", epsilon=1.0)


def test_records_are_not_in_the_json_unless_asked_for(cohort):
    """The genotype matrix is the sensitive payload. Serialising it by default would put real-
    shaped records into logs and audit entries that only need the figures."""
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="marginal", epsilon=1.0), membership_trials=3)
    assert "records" not in r.to_json()
    assert "records" in r.to_json(include_records=True)
    assert len(r.to_json(include_records=True)["records"]) == len(r.genotypes)


# ------------------------------------------------------------------------------- the trade-off
def test_more_noise_costs_utility(cohort):
    g, pops = cohort
    tight = build(g, pops, TwinConfig(mode="marginal", epsilon=1.0), membership_trials=5)
    loose = build(g, pops, TwinConfig(mode="marginal", epsilon=None), membership_trials=5)
    assert (tight.utility["allele_frequency_corr"]
            < loose.utility["allele_frequency_corr"])
    assert tight.membership["auc"] < loose.membership["auc"]


def test_bigger_blocks_keep_more_linkage_and_leak_more(cohort):
    """The knob has to move both things at once, or it is not a trade-off."""
    g, pops = cohort
    small = build(g, pops, TwinConfig(mode="blocks", block_size=4), membership_trials=5)
    large = build(g, pops, TwinConfig(mode="blocks", block_size=g.shape[1] // 2),
                  membership_trials=5)
    assert large.utility["ld_retained"] > small.utility["ld_retained"]
    assert large.reidentification["distance_ratio"] < small.reidentification["distance_ratio"]


def test_the_marginal_generator_destroys_linkage(cohort):
    """It draws each variant independently, so whatever LD it scores is sampling noise, well under
    what a resample of the real cohort reaches."""
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="marginal", epsilon=None), membership_trials=3)
    assert r.utility["ld_retained"] < 0.5


def test_utility_is_reported_against_a_reachable_ceiling(cohort):
    """r^2 and classifier accuracy both have ceilings set by the cohort, not by the generator.
    Reporting a raw number against 1.0 would understate every twin."""
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="marginal", epsilon=None), membership_trials=3)
    u = r.utility
    assert 0.0 < u["ld_r2_corr_ceiling"] <= 1.0
    assert u["population_accuracy_real"] >= u["population_accuracy_baseline"]
    assert u["task_utility_retained"] is not None


# ------------------------------------------------------------------------------- the mechanics
def test_the_same_seed_gives_the_same_twin(cohort):
    g, pops = cohort
    a = build(g, pops, TwinConfig(mode="blocks", block_size=8, seed=4), membership_trials=3)
    b = build(g, pops, TwinConfig(mode="blocks", block_size=8, seed=4), membership_trials=3)
    assert np.array_equal(a.genotypes, b.genotypes)
    assert a.to_json() == b.to_json()


def test_a_different_seed_gives_a_different_twin(cohort):
    g, pops = cohort
    a = build(g, pops, TwinConfig(mode="blocks", block_size=8, seed=4), membership_trials=3)
    b = build(g, pops, TwinConfig(mode="blocks", block_size=8, seed=5), membership_trials=3)
    assert not np.array_equal(a.genotypes, b.genotypes)


def test_the_holdout_is_never_used_to_build_the_twin(cohort):
    """The holdout is the only honest yardstick for both risk metrics, so a generator that leaked
    into it would quietly flatter every number. At a block size spanning the genome each synthetic
    record is some real donor's row, and none of them may be a holdout donor's."""
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="blocks", block_size=g.shape[1], seed=3),
              holdout_fraction=0.25, membership_trials=3)
    rng = np.random.default_rng(3)
    perm = rng.permutation(len(g))
    holdout = {tuple(int(x) for x in g[i]) for i in perm[: max(1, round(len(g) * 0.25))]}
    train = {tuple(int(x) for x in g[i]) for i in perm[max(1, round(len(g) * 0.25)):]}
    for row in r.genotypes:
        key = tuple(int(x) for x in row)
        assert key in train
        assert key not in holdout - train


def test_the_twin_follows_the_cohorts_population_mix(cohort):
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="marginal", epsilon=None, n_records=500),
              membership_trials=3)
    assert len(r.genotypes) == 500
    assert len(r.populations) == 500
    assert set(r.populations) <= set(pops)


def test_n_records_is_independent_of_the_source_size(cohort):
    g, pops = cohort
    r = build(g, pops, TwinConfig(mode="marginal", epsilon=None, n_records=37),
              membership_trials=3)
    assert r.genotypes.shape == (37, g.shape[1])
    assert r.to_json()["n_records"] == 37


def test_the_source_split_is_reported(cohort):
    g, pops = cohort
    r = build(g, pops, TwinConfig(), holdout_fraction=0.25, membership_trials=3)
    s = r.source
    assert s["n_training"] + s["n_holdout"] == s["n_donors"] == len(g)
    assert s["n_holdout"] == round(len(g) * 0.25)


def test_sweep_returns_one_report_per_configuration_without_records(cohort):
    g, pops = cohort
    cfgs = [TwinConfig(mode="marginal", epsilon=1.0), TwinConfig(mode="blocks", block_size=8)]
    out = sweep(g, pops, cfgs, membership_trials=3)
    assert len(out) == 2
    assert all("records" not in r for r in out)
    assert [r["config"]["mode"] for r in out] == ["marginal", "blocks"]


# ------------------------------------------------------------------------------------ bad input
@pytest.mark.parametrize("kwargs, match", [
    ({"mode": "wishful"}, "mode must be one of"),
    ({"block_size": 0}, "block_size must be at least 1"),
    ({"epsilon": 0.0}, "epsilon must be positive"),
    ({"epsilon": -1.0}, "epsilon must be positive"),
    ({"n_records": 0}, "n_records must be at least 1"),
])
def test_bad_configuration_is_refused(kwargs, match):
    with pytest.raises(ValueError, match=match):
        TwinConfig(**kwargs)


def test_mismatched_population_labels_are_refused(cohort):
    g, pops = cohort
    with pytest.raises(ValueError, match="labels for"):
        build(g, pops[:-1])


def test_an_empty_cohort_is_refused():
    with pytest.raises(ValueError, match="non-empty"):
        build(np.zeros((0, 5), dtype=np.int8), [])


def test_a_cohort_too_small_to_split_is_refused():
    g = np.zeros((2, 10), dtype=np.int8)
    with pytest.raises(ValueError, match="too few to split"):
        build(g, ["EUR", "EUR"])


@pytest.mark.parametrize("fraction", [0.0, 1.0, -0.1, 1.5])
def test_a_nonsense_holdout_fraction_is_refused(cohort, fraction):
    g, pops = cohort
    with pytest.raises(ValueError, match="holdout_fraction"):
        build(g, pops, holdout_fraction=fraction)


def test_reidentification_needs_a_holdout():
    with pytest.raises(ValueError, match="holdout"):
        reidentification_risk(np.zeros((3, 4), dtype=np.int8),
                              np.zeros((3, 4), dtype=np.int8),
                              np.zeros((0, 4), dtype=np.int8))


# ------------------------------------------------------------------------------- the statistics
def test_auc_is_a_half_when_the_scores_are_identical():
    x = np.array([1.0, 2.0, 3.0])
    assert _auc(x, x.copy()) == pytest.approx(0.5)


def test_auc_is_one_when_members_separate_cleanly():
    assert _auc(np.array([5.0, 6.0]), np.array([1.0, 2.0])) == pytest.approx(1.0)
    assert _auc(np.array([1.0, 2.0]), np.array([5.0, 6.0])) == pytest.approx(0.0)


def test_membership_reports_its_uncertainty(cohort):
    g, _ = cohort
    out = membership_risk(g[:40], g[:40], g[40:80], g[80:], trials=8)
    assert out["auc_ci95_halfwidth"] is not None
    # Derived from the unrounded mean, so it can differ from the rounded auc in the last place.
    assert out["advantage_over_chance"] == pytest.approx(abs(out["auc"] - 0.5) * 2, abs=1e-3)


def test_a_single_trial_reports_no_interval_rather_than_a_false_one(cohort):
    """One trial has no spread to measure. Reporting 0.0 would read as certainty."""
    g, _ = cohort
    out = membership_risk(g[:40], g[:40], g[40:80], g[80:], trials=1)
    assert out["auc_ci95_halfwidth"] is None
