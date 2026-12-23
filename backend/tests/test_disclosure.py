"""Tests for the cumulative disclosure firewall (app.core.disclosure).

These tests pin the behaviour the module exists for, including the three cases the pairwise
differencing detector in app.core.anomaly provably cannot catch.
"""

from __future__ import annotations

import numpy as np
import pytest

from app.core.anomaly import AnomalyConfig, AnomalyMonitor, QueryEvent
from app.core.dataset import Dataset
from app.core.disclosure import (
    DisclosureConfig,
    DisclosureLedger,
    Measurement,
    coalition_of,
    fidelity_from_protections,
    measurement_from_release,
)


@pytest.fixture(scope="module")
def ds() -> Dataset:
    return Dataset.synthetic(seed=1337)


def mk(ref: str, cohort, variants=(0, 1, 2), fidelity: float = 1.0, record: bool = False,
       ts: float = 0.0) -> Measurement:
    return Measurement(query_ref=ref, cohort=frozenset(cohort), variants=frozenset(variants),
                       fidelity=fidelity, record_level=record, ts=ts)


# --------------------------------------------------------------------- the core computation
def test_resolution_zero_without_measurements(ds):
    led = DisclosureLedger(ds)
    res, counts = led.resolution([])
    assert res.shape == (ds.n_donors,)
    assert res.max() == 0.0
    assert counts.max() == 0


def test_single_large_cohort_resolves_nobody(ds):
    """One aggregate answer over many donors constrains each of them only weakly."""
    led = DisclosureLedger(ds)
    res, _ = led.resolution([mk("q1", range(1, 101))])
    assert res.max() == pytest.approx(0.01, abs=1e-6)  # 1/|C| for a single indicator row


def test_pairwise_difference_fully_resolves_the_odd_donor_out(ds):
    """The classic tracker attack: C and C+{d} pin donor d exactly."""
    led = DisclosureLedger(ds)
    res, _ = led.resolution([mk("q1", range(1, 51)), mk("q2", range(1, 50))])
    assert res[49] == pytest.approx(1.0, abs=1e-9)  # donor 50
    assert res[0] < 0.1  # everyone else stays blurred


def test_three_way_chain_resolves_a_donor_that_no_pair_reveals(ds):
    """THE central claim. Cohorts of 60, 40 and 20 donors: no PAIR differs by fewer than
    k_min=20 donors, so the pairwise differencing guard never fires -- yet the three answers
    together isolate the 20 donors in the innermost set."""
    k_min = 20
    c1, c2, c3 = set(range(1, 61)), set(range(1, 41)), set(range(1, 21))

    # Every pair differs by exactly 20 donors, i.e. NOT < k_min, so the existing guard is silent.
    monitor = AnomalyMonitor(AnomalyConfig(k_min=k_min))
    events = [QueryEvent(ts=float(i), variants=frozenset({0, 1}), cohort_ids=frozenset(c))
              for i, c in enumerate((c1, c2, c3))]
    assessments = [monitor.observe(1, ev) for ev in events]
    assert not any(a.blocked for a in assessments), "pairwise guard should not fire here"

    # The cumulative ledger resolves the inner 20 donors from the same three answers.
    led = DisclosureLedger(ds)
    res, _ = led.resolution([mk("q1", c1), mk("q2", c2), mk("q3", c3)])
    assert res[:20].min() == pytest.approx(0.05, abs=1e-6)  # 1/20 each within the inner block
    # ...and once a fourth answer splits the inner block, a donor is pinned outright.
    res4, _ = led.resolution([mk("q1", c1), mk("q2", c2), mk("q3", c3), mk("q4", range(1, 20))])
    assert res4[19] == pytest.approx(1.0, abs=1e-9)  # donor 20


def test_repeating_a_query_adds_no_knowledge(ds):
    """Asking the same question twice must not be penalised: the row space is unchanged."""
    led = DisclosureLedger(ds)
    once, _ = led.resolution([mk("q1", range(1, 41))])
    twice, _ = led.resolution([mk("q1", range(1, 41)), mk("q2", range(1, 41))])
    assert np.allclose(once, twice)


def test_variant_scoping_keeps_disjoint_queries_independent(ds):
    """Two cohorts that differ by one donor but share no variant must not resolve anyone:
    subtracting answers about different statistics tells you nothing."""
    led = DisclosureLedger(ds)
    res, _ = led.resolution([mk("q1", range(1, 51), variants=(0, 1)),
                             mk("q2", range(1, 50), variants=(7, 8))])
    assert res.max() < 1.0 - 1e-9


def test_record_level_release_resolves_its_donors_completely(ds):
    led = DisclosureLedger(ds)
    res, counts = led.resolution([mk("r1", [3, 4], variants=(0, 1, 2), record=True)])
    assert res[2] == pytest.approx(1.0)
    assert res[3] == pytest.approx(1.0)
    assert counts[2] == 3


# --------------------------------------------------------------------- protections / fidelity
def test_fidelity_is_one_for_exact_counts_and_falls_with_noise():
    exact = fidelity_from_protections(100, 10, None, None)
    noised = fidelity_from_protections(100, 10, None, 0.5)
    binned = fidelity_from_protections(100, 10, 0.05, None)
    assert exact == 1.0
    assert 0.0 < noised < 1.0
    assert 0.0 < binned < 1.0
    assert fidelity_from_protections(100, 10, None, 0.1) < noised  # less epsilon -> more noise


def test_blurred_answers_resolve_less_than_exact_ones(ds):
    led = DisclosureLedger(ds)
    exact, _ = led.resolution([mk("q1", range(1, 51)), mk("q2", range(1, 50))])
    blurred, _ = led.resolution([mk("q1", range(1, 51), fidelity=0.3),
                                 mk("q2", range(1, 50), fidelity=0.3)])
    assert exact[49] == pytest.approx(1.0)
    assert blurred[49] == pytest.approx(0.3, abs=1e-6)


# --------------------------------------------------------------------- assessment + explanation
def test_assess_blocks_the_differencing_release_and_names_the_witness(ds):
    led = DisclosureLedger(ds)
    led.record("1", mk("q1", range(1, 51), ts=1.0))
    a = led.assess(["1"], mk("q2", range(1, 50), ts=2.0))
    assert a.action == "block"
    assert "cumulative_resolution_block" in a.reasons
    assert a.max_resolution == pytest.approx(1.0)
    assert a.prior_max_resolution < 0.1
    assert [c.donor_id for c in a.crossings][:1] == [50]
    assert a.crossings[0].direct is True
    # the explanation must name the earlier approval that created the risk, and be minimal
    assert a.witness == ["q1", "q2"]


def test_assess_allows_a_harmless_first_query(ds):
    led = DisclosureLedger(ds)
    a = led.assess(["1"], mk("q1", range(1, 201)))
    assert a.action == "allow"
    assert a.crossings == []
    assert a.witness == []


def test_an_already_resolved_donor_does_not_mask_a_new_crossing(ds):
    """Regression: judging the GLOBAL maximum would wave every later release through once any one
    donor reached resolution 1.0. The firewall must judge each release's own marginal effect."""
    led = DisclosureLedger(ds)
    # donor 50 is already fully resolved by two earlier answers on variants 0-2
    led.record("1", mk("q1", range(1, 51), variants=(0, 1, 2), ts=1.0))
    led.record("1", mk("q2", range(1, 50), variants=(0, 1, 2), ts=2.0))
    assert led.resolution(led.measurements(["1"]))[0][49] == pytest.approx(1.0)

    # a fresh differencing pair on DIFFERENT variants isolates donor 150 and must still be caught
    led.record("1", mk("q3", range(101, 151), variants=(9, 10), ts=3.0))
    a = led.assess(["1"], mk("q4", range(101, 150), variants=(9, 10), ts=4.0))
    assert a.action == "block"
    assert 150 in [c.donor_id for c in a.crossings]
    assert 50 not in [c.donor_id for c in a.crossings], "old news is not a new crossing"


def test_repeating_a_resolved_query_is_allowed_and_explained(ds):
    led = DisclosureLedger(ds)
    led.record("1", mk("q1", range(1, 51), ts=1.0))
    led.record("1", mk("q2", range(1, 50), ts=2.0))
    a = led.assess(["1"], mk("q3", range(1, 50), ts=3.0))
    assert a.action == "allow"
    assert "no_marginal_disclosure" in a.reasons


def test_assess_is_read_only(ds):
    led = DisclosureLedger(ds)
    led.assess(["1"], mk("q1", range(1, 51)))
    assert led.measurements(["1"]) == []


def test_time_gap_does_not_help_the_attacker(ds):
    """The whole point: a 20-minute spacing evades the sliding window but not the ledger."""
    led = DisclosureLedger(ds)
    led.record("1", mk("q1", range(1, 51), ts=0.0))
    a = led.assess(["1"], mk("q2", range(1, 50), ts=86_400.0))  # a day later
    assert a.action == "block"


# --------------------------------------------------------------------- coalitions
def test_coalition_composes_knowledge_across_requesters(ds):
    """Two institutions each stay individually harmless; jointly they isolate a donor."""
    led = DisclosureLedger(ds)
    led.record("1", mk("inst-a", range(1, 51), ts=1.0))  # institution A was answered earlier
    candidate = mk("inst-b", range(1, 50), ts=2.0)  # institution B now asks for 1..49

    alone = led.assess(["2"], candidate)
    assert alone.action == "allow", "B's own history holds nothing, so B alone looks harmless"
    assert alone.measurements_considered == 0

    joint = led.assess(coalition_of([1, 2]), candidate)
    assert joint.action == "block", "jointly, A's answer and B's request isolate donor 50"
    assert joint.measurements_considered == 1
    assert [c.donor_id for c in joint.crossings][:1] == [50]
    assert joint.witness == ["inst-a", "inst-b"]


def test_coalition_of_normalises_keys():
    assert coalition_of([3, 1, 1]) == ["1", "3"]


# --------------------------------------------------------------------- relatives
def test_relatives_are_exposed_through_recorded_pedigree_only(ds):
    """A resolved donor partially exposes their recorded relatives, attenuated by shared DNA,
    and never invents a relationship."""
    led = DisclosureLedger(ds)
    subject = next((d for d in range(1, ds.n_donors + 1)
                    if any(sh >= 0.25 for _o, _r, sh in ds.relatives.get(d, []))), None)
    assert subject is not None, "synthetic cohort should contain close relatives"

    res = np.zeros(ds.n_donors)
    res[subject - 1] = 1.0
    exposed = led.propagate(res)
    assert exposed, "a fully resolved donor should expose recorded relatives"
    top = exposed[0]
    assert top.direct is False
    assert top.via == subject
    assert top.donor_id != subject
    assert 0.0 < top.resolution <= 1.0
    assert top.resolution == pytest.approx(top.shared, abs=1e-9)
    # every exposed person is a real recorded relative of their attributed subject
    recorded = {o for o, _r, _s in ds.relatives.get(subject, [])}
    assert {e.donor_id for e in exposed if e.via == subject} <= recorded


def test_directly_queried_donors_are_not_double_counted_as_relatives(ds):
    led = DisclosureLedger(ds)
    res = np.ones(ds.n_donors)
    assert led.propagate(res) == []


def test_distant_relatives_below_the_floor_are_ignored(ds):
    led = DisclosureLedger(ds, DisclosureConfig(min_shared=0.6))
    res = np.zeros(ds.n_donors)
    res[0] = 1.0
    assert all(e.shared >= 0.6 for e in led.propagate(res))


# --------------------------------------------------------------------- persistence
def test_state_survives_a_round_trip_through_json(ds):
    led = DisclosureLedger(ds)
    led.record("1", mk("q1", range(1, 51), ts=1.0))
    led.record("1", measurement_from_release("q2", range(1, 50), (0, 1, 2), "frequency",
                                             bin_width=0.05, ts=2.0))
    blob = led.to_json()

    restored = DisclosureLedger(ds)
    restored.load_json(blob)
    assert [m.query_ref for m in restored.measurements(["1"])] == ["q1", "q2"]
    before = led.resolution(led.measurements(["1"]))[0]
    after = restored.resolution(restored.measurements(["1"]))[0]
    assert np.allclose(before, after)


def test_forget_clears_one_principal(ds):
    led = DisclosureLedger(ds)
    led.record("1", mk("q1", [1, 2, 3]))
    led.record("2", mk("q2", [4, 5, 6]))
    led.forget("1")
    assert led.measurements(["1"]) == []
    assert len(led.measurements(["2"])) == 1


def test_measurement_cap_drops_oldest(ds):
    led = DisclosureLedger(ds, DisclosureConfig(max_measurements=3))
    for i in range(5):
        led.record("1", mk(f"q{i}", [1, 2], ts=float(i)))
    assert [m.query_ref for m in led.measurements(["1"])] == ["q2", "q3", "q4"]


def test_measurement_from_release_marks_record_level():
    m = measurement_from_release("r", [1, 2], [0, 1], "record")
    assert m.record_level is True
    assert m.fidelity == 1.0


# --------------------------------------------------------------------- scale
def test_many_variants_cost_one_computation(ds):
    """A release over thousands of variants shares one cohort signature, so it must not blow up."""
    led = DisclosureLedger(ds)
    big = mk("q1", range(1, 101), variants=range(0, 2000))
    res, _ = led.resolution([big])
    assert res.max() == pytest.approx(0.01, abs=1e-6)
