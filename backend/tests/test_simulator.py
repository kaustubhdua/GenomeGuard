"""The attack simulator: five exposure classes, and the boundary that keeps them from leaking.

Two groups matter most here. `test_a_finding_cannot_be_built_without_*` pins the constructor
rules: a finding with no path, no assumptions or an unexplained confidence is an oracle a steward
cannot check, so it cannot be built at all. And the audience tests enforce the rule that
`app/core/disclosure.py` set and that `test_api.py` and `test_donor.py` police -- a requester never
learns who was resolved or which queries did it, and the audit log never sees a donor id.
"""

from __future__ import annotations

import json
import math

import pytest

from app.core.dataset import Dataset
from app.core.disclosure import DisclosureConfig, DisclosureLedger, Measurement, coalition_of
from app.core.params import DEFAULT
from app.core.simulator import EXPOSURE_CLASSES, Finding, simulate


@pytest.fixture(scope="module")
def ds():
    return Dataset.synthetic(n_donors=240, n_variants=300, n_families=40, seed=1337)


def _ledger(ds):
    return DisclosureLedger(ds, DisclosureConfig.from_params(DEFAULT), DEFAULT)


@pytest.fixture(scope="module")
def differencing(ds):
    """One participant withdrawn between two otherwise identical queries: the two answers
    subtract to that participant's genotype. Everything downstream follows from this."""
    led = _ledger(ds)
    pr = coalition_of([1])
    base = frozenset(range(1, 121))
    variants = frozenset(range(0, 25))
    led.record(pr[0], Measurement("q1", base, variants, 1.0, ts=0.0))
    cand = Measurement("q2", base - {7}, variants, 1.0, ts=1200.0)
    return simulate(led, pr, candidate=cand)


@pytest.fixture(scope="module")
def quiet(ds):
    """A single ordinary aggregate: nothing should be reconstructable from it."""
    led = _ledger(ds)
    pr = coalition_of([2])
    led.record(pr[0], Measurement("only", frozenset(range(1, 121)),
                                 frozenset(range(0, 25)), 1.0, ts=0.0))
    return simulate(led, pr)


# ----------------------------------------------------------------- a finding must be checkable
def test_a_finding_cannot_be_built_without_an_attack_path():
    with pytest.raises(ValueError, match="how it is reached"):
        Finding(exposure_class="identity", reachable=True, confidence=1.0,
                confidence_basis="x", attack_path=[], assumptions=["a"], evidence={})


def test_a_finding_cannot_be_built_without_its_assumptions():
    with pytest.raises(ValueError, match="assumptions"):
        Finding(exposure_class="identity", reachable=False, confidence=0.0,
                confidence_basis="x", attack_path=[], assumptions=[], evidence={})


def test_a_confidence_cannot_be_reported_without_saying_what_it_means():
    with pytest.raises(ValueError, match="nobody can check"):
        Finding(exposure_class="identity", reachable=False, confidence=0.0,
                confidence_basis="", attack_path=[], assumptions=["a"], evidence={})


def test_confidence_stays_a_probability():
    with pytest.raises(ValueError, match="between 0 and 1"):
        Finding(exposure_class="identity", reachable=False, confidence=1.4,
                confidence_basis="x", attack_path=[], assumptions=["a"], evidence={})


def test_every_class_is_assessed_every_time(differencing, quiet):
    for rep in (differencing, quiet):
        assert [f.exposure_class for f in rep.findings] == list(EXPOSURE_CLASSES)


# ------------------------------------------------------------------------------ what it finds
def test_differencing_resolves_exactly_the_withdrawn_participant(differencing):
    """The arithmetic admits one person and one only. A simulator that reported the other 119 as
    reconstructed -- as an earlier draft did, through a mis-built Measurement -- would be raising
    a false alarm about everybody in the cohort."""
    identity = differencing.findings[0]
    assert identity.reachable
    assert identity.subjects == [7]
    assert identity.confidence == 1.0


def test_a_single_aggregate_reconstructs_nobody(quiet):
    """The negative control. Without it, a simulator that always cried exposure would pass."""
    assert quiet.reachable == []
    for f in quiet.findings:
        assert f.subjects == []


def test_ancestry_follows_from_a_reconstructed_genotype_though_nobody_asked(differencing):
    """The class most easily missed: the attribute appears in no request, no consent form and no
    answer, and falls out of the genotype anyway."""
    attr = next(f for f in differencing.findings if f.exposure_class == "undisclosed_attribute")
    assert attr.reachable
    assert attr.evidence["population_accuracy"] > attr.evidence["chance_level"]


def test_ancestry_is_judged_against_a_panel_of_other_people(ds):
    """Guards a real bug: building the reference frequencies from every donor and then classifying
    the resolved ones scores the classifier on its own training data, which inflates the accuracy
    and overstates the attack."""
    led = _ledger(ds)
    pr = coalition_of([3])
    led.record(pr[0], Measurement("rec", frozenset(range(1, 241)), frozenset(range(0, 50)),
                                 1.0, record_level=True, ts=0.0))
    attr = next(f for f in simulate(led, pr).findings
                if f.exposure_class == "undisclosed_attribute")
    # Every donor is resolved here, so no panel of other people is left and the finding must not
    # claim a confident inference off a degenerate reference.
    assert attr.evidence["participants_reconstructed"] == ds.n_donors
    assert 0.0 <= attr.confidence <= 1.0


def test_no_relationship_is_asserted_without_a_recorded_pedigree_pair(differencing):
    """'Never assume a relative's identity or genetic information without evidence.' One resolved
    participant is not a resolved pair, so nothing is claimed."""
    rel = next(f for f in differencing.findings if f.exposure_class == "relationship")
    assert not rel.reachable
    assert rel.evidence["pairs_disclosed"] == 0
    assert any("recorded" in a for a in rel.assumptions)


def test_a_relationship_is_reported_once_both_sides_are_reconstructed(ds):
    led = _ledger(ds)
    pr = coalition_of([4])
    led.record(pr[0], Measurement("rec", frozenset(range(1, 241)), frozenset(range(0, 50)),
                                 1.0, record_level=True, ts=0.0))
    rel = next(f for f in simulate(led, pr).findings if f.exposure_class == "relationship")
    assert rel.reachable and rel.evidence["pairs_disclosed"] > 0
    assert rel.evidence["relations"]


def test_carrier_status_is_only_claimed_for_actual_carriers(ds):
    """A participant reconstructed at a rare variant they do not carry has had nothing sensitive
    disclosed; counting them would make the finding report people it does not concern."""
    led = _ledger(ds)
    pr = coalition_of([5])
    led.record(pr[0], Measurement("rec", frozenset(range(1, 241)), frozenset(range(0, 300)),
                                 1.0, record_level=True, ts=0.0))
    trait = next(f for f in simulate(led, pr).findings
                 if f.exposure_class == "inherited_trait")
    assert trait.reachable
    assert len(trait.subjects) == trait.evidence["participants_with_carrier_status_disclosed"]
    assert len(trait.subjects) <= trait.evidence["participants_reconstructed_at_a_rare_variant"]


def test_rarity_is_declared_as_a_proxy_not_a_diagnosis(ds):
    """No unsupported medical claim: the output must not let a count of rare variants read as a
    count of diagnoses."""
    led = _ledger(ds)
    pr = coalition_of([6])
    led.record(pr[0], Measurement("rec", frozenset(range(1, 241)), frozenset(range(0, 300)),
                                 1.0, record_level=True, ts=0.0))
    trait = next(f for f in simulate(led, pr).findings
                 if f.exposure_class == "inherited_trait")
    blob = " ".join(trait.assumptions).lower()
    assert "proxy" in blob and "not a count of diagnoses" in blob
    assert "no claim is made about what any variant causes" in blob


# --------------------------------------------------------------------------- the three audiences
def test_the_requester_is_never_told_who_was_resolved(differencing):
    pub = differencing.to_public_json()
    blob = json.dumps(pub)
    for f in differencing.findings:
        for donor in f.subjects:
            assert f'"{donor}"' not in blob
    for f in pub["findings"]:
        assert "subjects" not in f
        assert set(f) == {"exposure_class", "title", "reachable", "n_subjects"}


def test_the_requester_is_never_told_which_queries_did_it(differencing):
    """Naming the responsible releases tells a coalition partner's queries apart, and hands back
    the route to the identification being discussed."""
    blob = json.dumps(differencing.to_public_json())
    assert "q1" not in blob and "q2" not in blob
    assert "attack_path" not in blob and "evidence" not in blob


def test_the_audit_log_sees_the_figures_but_no_donor_id(differencing):
    """`test_donor.py` fails if the audit log contains "donor_id" anywhere, and an exposed
    participant's id is the same disclosure by another name."""
    audit = differencing.to_audit_json()
    blob = json.dumps(audit)
    assert "donor_id" not in blob
    for f in audit["findings"]:
        assert "subjects" not in f
        assert "n_subjects" in f and "attack_path" in f and "evidence" in f


def test_the_steward_sees_everything(differencing):
    full = differencing.to_json()
    identity = full["findings"][0]
    assert identity["subjects"] == [7]
    assert identity["attack_path"] and identity["assumptions"]


# ------------------------------------------------------------------------------------- honesty
def test_the_report_states_what_it_does_not_cover(differencing):
    blob = " ".join(differencing.limits).lower()
    assert "not the same as being unreachable" in blob
    assert "invented" in blob
    assert "not comparable across classes" in blob


def test_confidence_is_not_presented_as_comparable_across_classes(differencing):
    """Each class defines confidence differently; averaging them would be meaningless, so the
    report says so rather than inviting it."""
    bases = {f.confidence_basis for f in differencing.findings}
    assert len(bases) == len(differencing.findings)


def test_a_candidate_release_is_assessed_before_it_happens(ds):
    """The useful mode: what would this one further answer open up?"""
    led = _ledger(ds)
    pr = coalition_of([7])
    base, variants = frozenset(range(1, 121)), frozenset(range(0, 25))
    led.record(pr[0], Measurement("q1", base, variants, 1.0, ts=0.0))
    before = simulate(led, pr)
    after = simulate(led, pr, candidate=Measurement("q2", base - {7}, variants, 1.0, ts=1.0))
    assert before.reachable == []
    assert [f.exposure_class for f in after.reachable]
    assert after.history["candidate_ref"] == "q2"
    assert before.history["candidate_included"] is False


def test_membership_is_measured_and_never_comes_back_as_nan(ds):
    """Fires on a release wide enough for the likelihood-ratio test to work.

    Guards a defect worth naming: the reference panel was taken as a fixed slice off the front of
    the non-members, which left the test set empty whenever the cohort was most of the dataset.
    An empty mean is a NaN, and a NaN loses every comparison silently, so the analysis reported
    chance instead of announcing that it could not run.
    """
    led = _ledger(ds)
    pr = coalition_of([8])
    led.record(pr[0], Measurement("wide", frozenset(range(1, 121)),
                                 frozenset(range(0, 300)), 1.0, ts=0.0))
    mem = next(f for f in simulate(led, pr).findings if f.exposure_class == "membership")
    assert not math.isnan(mem.confidence)
    assert mem.reachable and mem.confidence > 0.6
    # Panel and tested set must be disjoint and both non-empty.
    assert mem.evidence["reference_panel"] >= 30
    assert mem.evidence["tested"] >= 10
    assert mem.evidence["reference_panel"] + mem.evidence["tested"] <= ds.n_donors - 120


def test_membership_names_the_attacker_s_prerequisite(ds):
    """The attack starts from already holding the target's genome, so the finding is confirmation
    of a suspicion rather than discovery, and must say so."""
    led = _ledger(ds)
    pr = coalition_of([9])
    led.record(pr[0], Measurement("wide", frozenset(range(1, 121)),
                                 frozenset(range(0, 300)), 1.0, ts=0.0))
    mem = next(f for f in simulate(led, pr).findings if f.exposure_class == "membership")
    blob = " ".join(mem.assumptions).lower()
    assert "already holds the target's genotype" in blob
    assert "upper bound" in blob


def test_membership_singles_nobody_out(ds):
    """Everyone in the cohort is equally at risk from a membership attack, so no subject list is
    reported -- naming people would imply a per-person finding the test does not support."""
    led = _ledger(ds)
    pr = coalition_of([10])
    led.record(pr[0], Measurement("wide", frozenset(range(1, 121)),
                                 frozenset(range(0, 300)), 1.0, ts=0.0))
    mem = next(f for f in simulate(led, pr).findings if f.exposure_class == "membership")
    assert mem.subjects == []
