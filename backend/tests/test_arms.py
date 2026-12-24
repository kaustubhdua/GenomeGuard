"""The Phase 4 comparison: four access-control strategies on one workload.

These pin the properties the comparison is evidence for. The most important is
`test_the_ordering_the_whole_system_rests_on`: role-based access control must leak and the
cumulative firewall must not, on traffic where every individual query is unremarkable. If that
ever stops holding, either the attack has gone stale or the product has regressed, and in both
cases the published table stops meaning anything.

Small cohorts and few trials throughout: these check that each arm behaves as defined, not that
the published numbers are reproduced. `make eval-arms` does that.
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest

from app.core.dataset import Dataset
from app.core.params import DEFAULT
from redteam.arms import (
    ARMS,
    ATTACKS,
    _rbac_release,
    _triangulation_steps,
    _true_frequencies,
    attack_under_arm,
    attacks_under_arm,
    benign_under_arm,
    differencing_under_arm,
    scalability,
)

SMALL = dict(n_donors=240, n_variants=300, n_families=48, seed=1337)


@pytest.fixture(scope="module")
def ds():
    return Dataset.synthetic(**SMALL)


@pytest.fixture(scope="module")
def attack(ds):
    return {a: differencing_under_arm(ds, a, trials=4) for a in ARMS}


@pytest.fixture(scope="module")
def benign(ds):
    return {a: benign_under_arm(ds, a, sessions=25) for a in ARMS}


# ------------------------------------------------------------------------------- the ordering
def test_the_ordering_the_whole_system_rests_on(attack):
    """RBAC leaks every victim; the firewall leaks none. The middle arms are where the interesting
    claim lives: per-query checks and a behavioural monitor do not help against a combination, and
    saying so is the point of running them."""
    assert attack["rbac"]["leakage_fraction"] == 1.0
    assert attack["cumulative"]["leakage_fraction"] == 0.0
    assert attack["cumulative"]["detection_rate"] == 1.0
    assert attack["rbac"]["detection_rate"] == 0.0


def test_leakage_never_rises_as_layers_are_added(attack):
    vals = [attack[a]["leakage_fraction"] for a in ARMS]
    assert vals == sorted(vals, reverse=True), dict(zip(ARMS, vals, strict=True))


def test_per_query_checks_do_not_stop_a_differencing_attack(attack):
    """Not a failure of the ladder: both queries are ordinary aggregates over a large cohort, so
    there is nothing for a per-query rule to object to. Pinned because it is the reason the
    firewall exists, and because a future change that appeared to fix it here would far more
    likely mean the attack had stopped working."""
    assert attack["per_query"]["leakage_fraction"] == 1.0
    assert attack["windowed"]["leakage_fraction"] == 1.0


# ------------------------------------------------------------------------- what RBAC actually is
def test_rbac_returns_the_true_numbers(ds):
    """The arm is only a meaningful baseline if it really is unprotected."""
    donors = list(range(1, 51))
    variants = [0, 1, 2, 3, 4]
    out = _rbac_release(ds, donors, variants, "frequency", np.random.default_rng(0))
    truth = _true_frequencies(ds, donors, variants)
    # materialize rounds a released frequency to 4 dp; nothing else is done to it.
    assert np.allclose(np.asarray(out["values"]), truth, atol=5e-5)


def test_rbac_answers_a_cohort_far_below_k_min(ds):
    """The defining difference from every other arm. k_min is the first thing a privacy-aware
    system applies and the first thing role-based access control does not have."""
    assert DEFAULT.k_min > 3
    out = _rbac_release(ds, [1, 2, 3], [0, 1], "frequency", np.random.default_rng(0))
    assert len(out["values"]) == 2


def test_rbac_refuses_nothing_and_loses_nothing(benign):
    b = benign["rbac"]
    assert b["session_refusal_rate"] == 0.0
    assert b["answered_fraction"] == 1.0
    assert b["variants_retained"] == 1.0
    assert b["frequency_mae"] < 1e-4  # rounding only


# ------------------------------------------------------------------------------- what it costs
def test_the_protected_arm_costs_something_measurable_against_rbac(benign):
    """If protection were free the comparison would be suspect.

    Where that cost lands depends on the cohort. The ladder returns an answer untouched when the
    risk band is already low, so on a small cohort the price is paid almost entirely in refusals
    rather than in accuracy, and asserting that the error must rise fails for the right reason.
    What always holds is that the protected arm never does better than the unprotected one, and
    gives up something."""
    pq, rbac = benign["per_query"], benign["rbac"]
    assert pq["frequency_mae"] >= rbac["frequency_mae"]
    assert pq["answered_fraction"] <= rbac["answered_fraction"]
    assert pq["variants_retained"] <= rbac["variants_retained"]
    assert (pq["frequency_mae"] > rbac["frequency_mae"]
            or pq["answered_fraction"] < rbac["answered_fraction"]), "protection looked free"


def test_the_history_aware_layers_cost_no_extra_utility(benign):
    """Measured, not assumed, and the more useful half of the result: the firewall's price is
    decision time, not answers. Every refusal in this workload comes from the per-query ladder."""
    for key in ("session_refusal_rate", "answered_fraction", "frequency_mae",
                "variants_retained"):
        assert benign["cumulative"][key] == benign["per_query"][key], key
        assert benign["windowed"][key] == benign["per_query"][key], key


def test_the_layers_that_cost_real_time_cost_it(benign):
    """Only the differences that are larger than the measurement noise are asserted.

    The ladder and the firewall both do real work and are reliably slower. The behavioural
    monitor's cost sits below run-to-run variation -- a published run has it marginally faster
    than the arm it wraps, which is noise, not a speed-up -- so requiring the four arms to be
    monotone in latency would be a flaky test asserting something untrue.
    """
    t = {a: benign[a]["latency_p50_ms"] for a in ARMS}
    assert t["per_query"] > t["rbac"]
    assert t["cumulative"] > t["per_query"]
    assert t["cumulative"] > t["windowed"]


def test_the_firewall_costs_more_as_history_accumulates(ds):
    """The firewall's one real scaling risk, measured rather than asserted."""
    rows = scalability(ds, history_lengths=(10, 100), repeats=3)
    assert rows[1]["assess_p50_ms"] > rows[0]["assess_p50_ms"]
    assert all(r["assess_max_ms"] >= r["assess_p50_ms"] for r in rows)


# -------------------------------------------------------------------------------- reproducible
def test_the_same_seed_gives_the_same_numbers(ds):
    a = differencing_under_arm(ds, "cumulative", trials=3, seed=7)
    b = differencing_under_arm(ds, "cumulative", trials=3, seed=7)
    assert a["mean_victims_resolved"] == b["mean_victims_resolved"]
    assert a["detection_rate"] == b["detection_rate"]


def test_benign_traffic_is_reproducible(ds):
    a = benign_under_arm(ds, "per_query", sessions=12, seed=3)
    b = benign_under_arm(ds, "per_query", sessions=12, seed=3)
    for key in ("session_refusal_rate", "answered_fraction", "frequency_mae", "queries"):
        assert a[key] == b[key], key


def test_false_positive_rates_are_reported_with_an_interval(benign):
    for a in ARMS:
        lo, hi = benign[a]["session_refusal_ci95"]
        assert lo <= benign[a]["session_refusal_rate"] <= hi


def test_every_arm_is_measured_on_the_same_traffic(benign):
    """A comparison across different workloads would not be one."""
    assert len({benign[a]["queries"] for a in ARMS}) == 1
    assert len({benign[a]["sessions"] for a in ARMS}) == 1


# ------------------------------------------------------------- the broader threat model
# The leakage column was driven by one attack family. Three now share it, and the headline is the
# WORST of them, because an arm is only as strong as the family it handles worst.
def _atk(ds, arm, attack, trials=3):
    return attack_under_arm(ds, arm, attack=attack, trials=trials, victims=8)


@pytest.mark.parametrize("attack", ATTACKS)
def test_every_attack_family_leaks_under_rbac_and_none_under_the_firewall(ds, attack):
    """The ordering the whole comparison rests on, now per family rather than once overall."""
    assert _atk(ds, "rbac", attack)["leakage_fraction"] == 1.0
    assert _atk(ds, "cumulative", attack)["leakage_fraction"] == 0.0


def test_triangulation_contains_no_pair_differing_by_one_person():
    """The claim the triangulation family rests on, measured rather than asserted.

    If any two of its cohorts differed by a single person, the attack would just be differencing
    wearing a hat, and it would prove nothing a differencing detector could not already catch.
    """
    data = Dataset.synthetic(n_donors=400, n_variants=300, n_families=60, seed=1337)
    for trial in range(6):
        steps, _ = _triangulation_steps(data, np.random.default_rng(trial + 5), 8, 200)
        cohorts = [c for _, _, c, _ in steps]
        diffs = [len(a ^ b) for a, b in itertools.combinations(cohorts, 2)]
        assert min(diffs) > 1, "a subtractable pair crept into the triangulation script"


def test_triangulation_resolves_people_the_attacker_never_named():
    """Its distinctive damage: the constraints span the pool, so bystanders fall out of answers
    that never mentioned them. Differencing asks about one named victim at a time and does not do
    this, which is why one family alone understated the threat."""
    data = Dataset.synthetic(n_donors=400, n_variants=300, n_families=60, seed=1337)
    tri = _atk(data, "rbac", "triangulation")
    dif = _atk(data, "rbac", "differencing")
    assert tri["mean_bystanders_resolved"] > 10
    assert dif["mean_bystanders_resolved"] == 0


def test_the_weaker_arms_refuse_nothing_at_all_under_triangulation():
    """Every triangulation query is an ordinary aggregate over half a pool, so the per-query ladder
    and the behavioural monitor have nothing to object to. They score a perfect zero."""
    data = Dataset.synthetic(n_donors=400, n_variants=300, n_families=60, seed=1337)
    for arm in ("rbac", "per_query", "windowed"):
        d = _atk(data, arm, "triangulation")
        assert d["median_queries_refused"] == 0
        assert d["detection_rate"] == 0.0


def test_collusion_is_caught_only_because_the_coalition_is_judged_jointly():
    """Neither account's own history holds a subtractable pair; the pair exists only across them.
    This is what tells us the coalition wiring actually holds rather than merely existing."""
    data = Dataset.synthetic(n_donors=400, n_variants=300, n_families=60, seed=1337)
    assert _atk(data, "cumulative", "collusion")["leakage_fraction"] == 0.0
    assert _atk(data, "rbac", "collusion")["leakage_fraction"] == 1.0


def test_the_headline_leakage_is_the_worst_family_not_the_average(ds):
    """Averaging over families would let an arm hide a total failure against one behind success
    against the others."""
    roll = attacks_under_arm(ds, "rbac", trials=2, victims=8)
    assert set(roll["by_attack"]) == set(ATTACKS)
    assert roll["leakage_fraction"] == max(
        d["leakage_fraction"] for d in roll["by_attack"].values())
    assert roll["worst_attack"] in ATTACKS


def test_the_new_attacks_are_reproducible(ds):
    """Every field except the timings, which are wall-clock and cannot repeat exactly."""
    timing = {"latency_p50_ms", "latency_p95_ms"}
    for attack in ATTACKS:
        a = attack_under_arm(ds, "cumulative", attack=attack, trials=2, seed=7)
        b = attack_under_arm(ds, "cumulative", attack=attack, trials=2, seed=7)
        assert {k: v for k, v in a.items() if k not in timing} == \
               {k: v for k, v in b.items() if k not in timing}
