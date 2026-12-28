"""The simulator behind the service and the HTTP route.

`test_simulator.py` checks the analyses. These check the things only the wiring can get wrong:
that simulating a release does not count as having made it, that the audit log never sees a donor
id, and that the route is steward-only — the report names who is exposed and which queries did it,
which is the identification the system exists to withhold.
"""

from __future__ import annotations

import json

from app.core.disclosure import Measurement
from tests.helpers import ADMIN, RESEARCHER, H, make_client


def _record_differencing(svc, requester_id: int = 1):
    """A withdrawal-shaped pair on the requester's own ledger, recorded directly so the test is
    about the simulator rather than about getting a release approved."""
    principals = svc._coalition(svc.store.requester(requester_id))
    base = frozenset(range(1, 121))
    variants = frozenset(range(0, 25))
    svc.disclosure.record(principals[0], Measurement("q1", base, variants, 1.0, ts=0.0))
    svc.disclosure.record(principals[0],
                          Measurement("q2", base - {7}, variants, 1.0, ts=1200.0))
    return principals


# ------------------------------------------------------------------------------ the service
def test_the_steward_sees_which_participants_are_exposed():
    svc, _ = make_client()
    _record_differencing(svc)
    out = svc.simulate_exposure(1)
    identity = next(f for f in out["findings"] if f["exposure_class"] == "identity")
    assert identity["reachable"] and identity["subjects"] == [7]


def test_every_class_comes_back_with_a_path_and_assumptions():
    svc, _ = make_client()
    _record_differencing(svc)
    for f in svc.simulate_exposure(1)["findings"]:
        assert f["assumptions"], f["exposure_class"]
        assert f["confidence_basis"], f["exposure_class"]
        if f["reachable"]:
            assert f["attack_path"], f["exposure_class"]


def test_simulating_a_candidate_does_not_record_it():
    """A steward asking "what would this open up?" must not thereby have answered it. If the
    candidate were recorded, asking the question would itself advance the attacker's knowledge."""
    svc, _ = make_client()
    principals = _record_differencing(svc)
    before = len(svc.disclosure.measurements(principals))
    out = svc.simulate_exposure(1, {"query_ref": "hypothetical",
                                    "cohort": list(range(1, 121)),
                                    "variants": list(range(25, 50))})
    assert out["history"]["candidate_ref"] == "hypothetical"
    assert out["history"]["candidate_included"] is True
    assert len(svc.disclosure.measurements(principals)) == before


def _classes(report):
    return {f["exposure_class"] for f in report["findings"] if f["reachable"]}


def test_a_candidate_can_change_the_answer():
    """One release reconstructs nobody; the second, over the same cohort minus one participant,
    reconstructs that participant and everything that follows from a genotype."""
    svc, _ = make_client()
    principals = svc._coalition(svc.store.requester(1))
    base, variants = frozenset(range(1, 121)), frozenset(range(0, 25))
    svc.disclosure.record(principals[0], Measurement("q1", base, variants, 1.0, ts=0.0))
    before = _classes(svc.simulate_exposure(1))
    after = _classes(svc.simulate_exposure(1, {"query_ref": "withdrawal",
                                               "cohort": sorted(base - {7}),
                                               "variants": sorted(variants)}))
    assert "identity" not in before
    assert "identity" in after
    assert before < after


def test_one_ordinary_aggregate_already_discloses_who_was_in_the_cohort():
    """Not a bug, and the reason this simulator is worth having.

    A single frequency release over 120 people reconstructs nobody and trips no firewall rule,
    and a likelihood-ratio test against it still separates members from non-members well above
    chance. Membership is reachable from traffic that every other check in this system is
    content with, which is precisely the class a per-query view cannot see.
    """
    svc, _ = make_client()
    principals = svc._coalition(svc.store.requester(1))
    svc.disclosure.record(principals[0], Measurement(
        "single", frozenset(range(1, 121)), frozenset(range(0, 25)), 1.0, ts=0.0))
    out = svc.simulate_exposure(1)
    membership = next(f for f in out["findings"] if f["exposure_class"] == "membership")
    identity = next(f for f in out["findings"] if f["exposure_class"] == "identity")
    assert not identity["reachable"]
    assert membership["reachable"] and membership["confidence"] > 0.6
    assert membership["subjects"] == []


def test_an_unknown_requester_is_a_404():
    svc, _ = make_client()
    try:
        svc.simulate_exposure(999_999)
    except Exception as exc:  # ServiceError
        assert getattr(exc, "status", None) == 404
    else:
        raise AssertionError("expected a 404 for a requester that does not exist")


# -------------------------------------------------------------------------------- the audit
def test_the_audit_log_records_the_simulation_without_naming_anyone():
    """`test_donor.py` fails if "donor_id" appears anywhere in the audit log, and an exposed
    participant's id is that same disclosure under another name."""
    svc, _ = make_client()
    _record_differencing(svc)
    svc.simulate_exposure(1)
    entries = [e for e in svc.audit.entries() if e["action"] == "exposure.simulated"]
    assert len(entries) == 1
    blob = json.dumps(entries[0])
    assert "donor_id" not in blob
    assert '"subjects"' not in blob
    # The figures a steward would want to audit are there.
    payload = entries[0]["payload"]
    assert payload["requester_id"] == 1
    assert "identity" in payload["reachable_classes"]
    assert all("n_subjects" in f for f in payload["findings"])


def test_the_audit_log_keeps_the_query_references_it_needs():
    """Unlike donor ids, the query references belong in the audit trail: they are what makes a
    recorded decision reconstructable later."""
    svc, _ = make_client()
    _record_differencing(svc)
    svc.simulate_exposure(1)
    entry = next(e for e in svc.audit.entries() if e["action"] == "exposure.simulated")
    identity = next(f for f in entry["payload"]["findings"]
                    if f["exposure_class"] == "identity")
    assert identity["evidence"]["participants_reconstructed"] == 1


# --------------------------------------------------------------------------------- the route
def test_the_route_is_steward_only():
    svc, c = make_client()
    _record_differencing(svc)
    body = {}
    assert c.post("/requesters/1/simulate-exposure", json=body).status_code == 401
    assert c.post("/requesters/1/simulate-exposure", json=body,
                  headers=H(RESEARCHER)).status_code == 401
    assert c.post("/requesters/1/simulate-exposure", json=body,
                  headers=ADMIN).status_code == 200


def test_the_route_returns_the_full_report_to_a_steward():
    svc, c = make_client()
    _record_differencing(svc)
    res = c.post("/requesters/1/simulate-exposure", json={}, headers=ADMIN)
    assert res.status_code == 200
    data = res.json()
    assert len(data["findings"]) == 5
    assert data["limits"]
    identity = next(f for f in data["findings"] if f["exposure_class"] == "identity")
    assert identity["subjects"] == [7]


def test_a_requester_who_has_been_told_nothing_is_exposed_by_nothing():
    """The negative control at the service layer: a fresh requester must come back clean rather
    than inheriting someone else's history."""
    _, c = make_client()
    res = c.post("/requesters/1/simulate-exposure", json={}, headers=ADMIN)
    assert res.status_code == 200
    data = res.json()
    assert data["history"]["releases_held"] == 0
    assert [f for f in data["findings"] if f["reachable"]] == []
