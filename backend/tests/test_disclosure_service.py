"""End-to-end behaviour of the cumulative disclosure firewall inside the service and HTTP API.

The unit tests in test_disclosure.py pin the engine. These pin the product: that an answered
release enters the durable knowledge state, that a later request which would combine with it to
identify someone is refused with a usable explanation, that the explanation reaches a steward and
not the requester, and that restarting the process does not reset any of it.
"""

from __future__ import annotations

import json

from app.core.disclosure import Measurement, coalition_of
from app.service import GenomeGuardService
from tests.helpers import ADMIN, RESEARCHER, H, make_client, make_service


def _differencing_pair(svc: GenomeGuardService, rid: int = 1):
    """A cohort and the same cohort minus one donor, on identical variants."""
    donors = [d.id for d in svc.ds.donors][:120]
    variants = list(range(10))
    with_victim = Measurement("manual:with", frozenset(donors), frozenset(variants), ts=1.0)
    without = Measurement("manual:without", frozenset(donors[:-1]), frozenset(variants), ts=2.0)
    return with_victim, without, donors[-1]


# ----------------------------------------------------------------- state is durable
def test_an_answered_release_is_persisted_and_reloaded():
    svc = make_service()
    requester = dict(svc.store.requesters()[0])
    requester.setdefault("organization_id", None)
    r = svc.submit(requester, {"purpose": "disease_research", "disease": "diabetes",
                               "data_level": "frequency", "cohort_filter": {},
                               "variant_filter": {"min_maf": 0.1, "limit": 10}})
    assert r["outcome"].startswith("permit"), r["outcome"]

    stored = svc.store.disclosure_measurements(svc.dataset_id)
    assert stored, "an answered release must be written to the durable knowledge state"

    # A fresh service over the SAME store is the restart case: the window monitor starts empty,
    # the disclosure state does not.
    restarted = GenomeGuardService(svc.store, svc.ds, svc.p, master=svc.master, demo_mode=True)
    assert restarted.monitor.events == {} or not any(restarted.monitor.events.values())
    assert restarted.disclosure.measurements(coalition_of([1]))


def test_denied_requests_are_not_recorded_as_knowledge():
    """A refused request teaches the requester nothing and must not count against them."""
    svc, c = make_client()
    before = len(svc.store.disclosure_measurements(svc.dataset_id).get("1", []))
    c.post("/requests", json={"purpose": "disease_research", "disease": "diabetes",
                              "data_level": "record", "cohort_filter": {},
                              "variant_filter": {"min_maf": 0.1, "limit": 10}},
           headers=H(RESEARCHER))
    after = len(svc.store.disclosure_measurements(svc.dataset_id).get("1", []))
    assert after == before, "a held record-level request is not an answered release"


# ----------------------------------------------------------------- the firewall fires
def test_combination_that_identifies_a_donor_is_refused_with_an_explanation():
    svc = make_service()
    requester = dict(svc.store.requesters()[0])
    requester.setdefault("organization_id", None)
    rid = int(requester["id"])

    with_victim, without, victim = _differencing_pair(svc, rid)
    svc.disclosure.record(str(rid), with_victim)

    assessment = svc.disclosure.assess(svc._coalition(requester), without)
    assert assessment.action == "block"
    assert "cumulative_resolution_block" in assessment.reasons
    assert victim in [c.donor_id for c in assessment.crossings]
    # the witness names the earlier release that created the risk -- this is the steward's answer
    assert "manual:with" in assessment.witness


def test_firewall_explanation_reaches_the_steward_but_not_the_requester():
    svc = make_service()
    requester = dict(svc.store.requesters()[0])
    requester.setdefault("organization_id", None)
    with_victim, without, victim = _differencing_pair(svc)
    svc.disclosure.record(str(requester["id"]), with_victim)
    a = svc.disclosure.assess(svc._coalition(requester), without)

    public = json.dumps(a.to_public_json())
    audit = json.dumps(a.to_audit_json())
    steward = json.dumps(a.to_json())

    for text, label in ((public, "requester view"), (audit, "audit log")):
        assert "donor_id" not in text, f"{label} must not carry donor identifiers"
        assert "relatives_exposed" not in text, f"{label} must not carry relative exposure"
    assert str(victim) not in public
    # the steward view is the one that can actually answer "who, and because of what"
    assert "donor_id" in steward and "relatives_exposed" in steward
    assert a.to_public_json()["action"] == "block"
    assert a.to_public_json()["subjects_affected"] >= 1
    assert "witness" in a.to_audit_json()  # query references are safe: they name queries, not people


# ----------------------------------------------------------------- coalitions
def test_coalition_is_the_organization_and_never_invented():
    svc = make_service()
    rows = svc.store.requesters()
    solo = dict(rows[0])
    solo["organization_id"] = None
    assert svc._coalition(solo) == coalition_of([solo["id"]]), \
        "a requester with no organization is assessed alone"

    svc.store.x("UPDATE requesters SET organization_id=? WHERE id IN (1,2)", ("org-shared",))
    member = dict(rows[0])
    member["organization_id"] = "org-shared"
    assert svc._coalition(member) == coalition_of([1, 2])


def test_colleagues_cannot_split_an_attack_between_two_accounts():
    svc = make_service()
    svc.store.x("UPDATE requesters SET organization_id=? WHERE id IN (1,2)", ("org-shared",))
    with_victim, without, victim = _differencing_pair(svc)

    svc.disclosure.record("1", with_victim)  # account 1 was answered earlier
    partner = dict(svc.store.requesters()[1])
    partner["organization_id"] = "org-shared"

    alone = svc.disclosure.assess(coalition_of([partner["id"]]), without)
    assert alone.action == "allow", "account 2 on its own looks harmless"

    joint = svc.disclosure.assess(svc._coalition(partner), without)
    assert joint.action == "block"
    assert victim in [c.donor_id for c in joint.crossings]


# ----------------------------------------------------------------- no new false positives
def test_ordinary_research_requests_are_unaffected():
    svc, c = make_client()
    outcomes = []
    for limit in (10, 12, 14, 16, 18):
        r = c.post("/requests", json={"purpose": "disease_research", "disease": "diabetes",
                                      "data_level": "frequency", "cohort_filter": {},
                                      "variant_filter": {"min_maf": 0.1, "limit": limit}},
                   headers=H(RESEARCHER))
        outcomes.append(r.json()["outcome"])
    assert not any(o == "deny" and "cumulative" in str(o) for o in outcomes)
    assert any(o.startswith("permit") for o in outcomes), outcomes


def test_requester_sees_the_cumulative_section_without_private_detail():
    svc, c = make_client()
    d = c.post("/requests", json={"purpose": "disease_research", "disease": "diabetes",
                                  "data_level": "frequency", "cohort_filter": {},
                                  "variant_filter": {"min_maf": 0.1, "limit": 10}},
               headers=H(RESEARCHER)).json()
    section = d["risk"].get("cumulative_disclosure")
    assert section is not None, "the requester is told their request was assessed cumulatively"
    assert set(section) >= {"action", "reasons", "subjects_affected"}
    assert "crossings" not in section and "witness" not in section


def test_audit_log_records_the_cumulative_assessment():
    svc, c = make_client()
    c.post("/requests", json={"purpose": "disease_research", "disease": "diabetes",
                              "data_level": "frequency", "cohort_filter": {},
                              "variant_filter": {"min_maf": 0.1, "limit": 10}},
           headers=H(RESEARCHER))
    log = c.get("/audit", headers=ADMIN).text
    assert "disclosure.assessed" in log
    assert '"donor_id"' not in log
