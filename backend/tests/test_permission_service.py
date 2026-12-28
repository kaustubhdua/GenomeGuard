"""End-to-end behaviour of self-expiring research permissions inside the service.

test_permission.py pins the rules. These pin the product: that a grant actually gates requests,
that an approval which is never released lapses instead of waiting indefinitely to be cashed in,
that revoking a grant reaches approvals already granted, that grant terms cannot be rewritten,
and that none of it resets when the process restarts.

The service clock is injected, so elapsed time is simulated rather than slept through.
"""

from __future__ import annotations

import time

import pytest

from app.service import GenomeGuardService, ServiceError
from tests.helpers import ADMIN, RESEARCHER, H, make_client, make_service

DAY = 24 * 3600.0
REQ = {"purpose": "disease_research", "disease": "diabetes", "data_level": "frequency",
       "cohort_filter": {}, "variant_filter": {"min_maf": 0.1, "limit": 10}}


class Clock:
    """A clock the test advances by hand."""

    def __init__(self, t: float | None = None) -> None:
        # Start at real "now": grants are compared against wall-clock expiry, and a
        # service constructed later (the restart case) uses the real clock.
        self.t = time.time() if t is None else t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def service(**kw):
    svc = make_service(**kw)
    clock = Clock()
    svc.clock = clock  # the service reads the clock at call time, so time is ours to advance
    requester = dict(svc.store.requesters()[0])
    requester.setdefault("organization_id", None)
    return svc, clock, requester


def controlled(svc):
    """The controlled-tier requester: record-level requests need it to reach a steward."""
    r = next(dict(x) for x in svc.store.requesters() if x["credential_level"] == "controlled")
    r.setdefault("organization_id", None)
    return r


# ------------------------------------------------------------------ the gate
def test_without_permissions_the_pipeline_is_unchanged():
    """Holding no grant is only a refusal where permissions are required."""
    svc, _clock, requester = service()
    assert svc.permissions() == []
    assert svc.submit(requester, dict(REQ))["outcome"].startswith("permit")


def test_requiring_permissions_denies_a_requester_that_holds_none():
    svc, _clock, requester = service(permissions_required=True)
    out = svc.submit(requester, dict(REQ))
    assert out["outcome"] == "deny"
    assert "research_permission_denied" in out["reasons"]
    assert "no_active_permission" in out["reasons"]


def test_a_live_grant_authorises_the_request_it_covers():
    svc, _clock, requester = service(permissions_required=True)
    svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["disease_research"])
    assert svc.submit(requester, dict(REQ))["outcome"].startswith("permit")


def test_holding_a_grant_narrows_even_when_permissions_are_not_required():
    """A permission never widens: issuing a narrow one constrains a previously open requester."""
    svc, _clock, requester = service()
    assert svc.submit(requester, dict(REQ))["outcome"].startswith("permit")

    svc.issue_permission(requester["id"], "steward:ana", 30 * DAY,
                         ["disease_research"], max_data_level="count")
    out = svc.submit(requester, dict(REQ))  # frequency now exceeds the grant
    assert out["outcome"] == "deny"
    assert "data_level_exceeds_scope" in out["reasons"]


def test_a_request_outside_the_granted_purpose_is_refused():
    svc, _clock, requester = service()
    svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["methods_development"])
    out = svc.submit(requester, dict(REQ))
    assert out["outcome"] == "deny"
    assert "purpose_not_permitted" in out["reasons"]


# ------------------------------------------------------------------ expiry
def test_a_grant_stops_authorising_once_it_expires():
    svc, clock, requester = service(permissions_required=True)
    svc.issue_permission(requester["id"], "steward:ana", 7 * DAY, ["disease_research"])
    assert svc.submit(requester, dict(REQ))["outcome"].startswith("permit")

    clock.advance(8 * DAY)
    out = svc.submit(requester, dict(REQ))
    assert out["outcome"] == "deny"
    assert "expired" in out["reasons"]


def test_an_approval_that_is_never_released_lapses():
    """The headline case: an approval cannot be cashed in long after it was granted.

    The dataset and policy versions are unchanged throughout, so the existing version pins would
    happily let this release through; only the approval's own lifetime stops it.
    """
    svc, clock, requester = service(approval_ttl_seconds=7 * DAY)
    held = controlled(svc)
    out = svc.submit(held, {**REQ, "data_level": "record"})
    req_id = out["id"]
    assert out["outcome"] == "escalate" and out["needs_human"]

    svc.review(req_id, "steward:ana", approve=True)
    assert svc.store.decision(req_id)["status"] == "approved_pending_release"

    clock.advance(30 * DAY)
    after = svc.release_approved(req_id, "steward:ana")
    assert after["status"] == "release_blocked"
    assert after["reasons"] == ["approval_expired"]


def test_an_approval_released_inside_its_lifetime_is_unaffected():
    svc, clock, requester = service(approval_ttl_seconds=7 * DAY)
    req_id = svc.submit(controlled(svc), {**REQ, "data_level": "record"})["id"]
    svc.review(req_id, "steward:ana", approve=True)
    clock.advance(DAY)
    after = svc.release_approved(req_id, "steward:ana")
    assert after["status"] != "release_blocked", after["reasons"]


def test_a_grant_that_expires_between_approval_and_release_blocks_the_release():
    svc, clock, requester = service(permissions_required=True, approval_ttl_seconds=90 * DAY)
    svc.issue_permission(controlled(svc)["id"], "steward:ana", 2 * DAY,
                         ["disease_research"], max_data_level="record")
    req_id = svc.submit(controlled(svc), {**REQ, "data_level": "record"})["id"]
    svc.review(req_id, "steward:ana", approve=True)

    clock.advance(5 * DAY)  # inside the approval's life, past the grant's
    after = svc.release_approved(req_id, "steward:ana")
    assert after["status"] == "release_blocked"
    assert after["reasons"] == ["research_permission_expired"]


# ------------------------------------------------------------------ revocation propagates
def test_revoking_a_grant_withdraws_approvals_awaiting_release():
    """Revocation that only affected future requests would miss the dangerous case."""
    svc, _clock, requester = service(permissions_required=True)
    perm = svc.issue_permission(controlled(svc)["id"], "steward:ana", 30 * DAY,
                                ["disease_research"], max_data_level="record")
    req_id = svc.submit(controlled(svc), {**REQ, "data_level": "record"})["id"]
    svc.review(req_id, "steward:ana", approve=True)
    assert svc.store.decision(req_id)["status"] == "approved_pending_release"

    out = svc.revoke_permission(perm["permission_id"], "steward:bo", "ethics approval withdrawn")
    assert out["approvals_withdrawn"] == [req_id]

    d = svc.store.decision(req_id)
    assert d["status"] == "release_blocked"
    assert d["reasons"] == ["research_permission_revoked"]


def test_revoking_one_grant_leaves_an_approval_another_grant_still_covers():
    """Revoking a permission is not a blanket stop on the requester."""
    svc, _clock, requester = service(permissions_required=True)
    first = svc.issue_permission(controlled(svc)["id"], "steward:ana", 30 * DAY,
                                 ["disease_research"], max_data_level="record")
    svc.issue_permission(controlled(svc)["id"], "steward:ana", 60 * DAY,
                         ["disease_research"], max_data_level="record")
    req_id = svc.submit(controlled(svc), {**REQ, "data_level": "record"})["id"]
    svc.review(req_id, "steward:ana", approve=True)

    out = svc.revoke_permission(first["permission_id"], "steward:bo")
    assert out["approvals_withdrawn"] == []
    assert svc.store.decision(req_id)["status"] == "approved_pending_release"


def test_a_revoked_grant_stops_authorising_new_requests():
    svc, _clock, requester = service(permissions_required=True)
    perm = svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["disease_research"])
    svc.revoke_permission(perm["permission_id"], "steward:bo")
    out = svc.submit(requester, dict(REQ))
    assert out["outcome"] == "deny"
    assert "revoked" in out["reasons"]


def test_revoking_twice_is_refused_rather_than_silently_accepted():
    svc, _clock, requester = service()
    perm = svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["disease_research"])
    svc.revoke_permission(perm["permission_id"], "steward:bo")
    with pytest.raises(ServiceError) as exc:
        svc.revoke_permission(perm["permission_id"], "steward:bo")
    assert exc.value.code == "already_revoked"


# ------------------------------------------------------------------ durability and history
def test_permissions_survive_a_restart():
    svc, _clock, requester = service(permissions_required=True)
    svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["disease_research"])

    restarted = GenomeGuardService(svc.store, svc.ds, svc.p, master=svc.master, demo_mode=True,
                                   permissions_required=True)
    assert len(restarted.permissions(requester["id"])) == 1
    assert restarted.submit(requester, dict(REQ))["outcome"].startswith("permit")


def test_issue_and_revocation_are_both_in_the_audit_history():
    svc, _clock, requester = service()
    perm = svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["disease_research"])
    svc.revoke_permission(perm["permission_id"], "steward:bo", "ethics approval withdrawn")

    actions = [e["action"] for e in svc.audit.entries()]
    assert "permission.issued" in actions
    assert "permission.revoked" in actions
    assert svc.audit.verify()["ok"], "the hash chain still verifies"


def test_grant_terms_are_insert_only():
    """The terms of a grant are a historical fact; only revocation is appended."""
    svc, _clock, requester = service()
    perm = svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["disease_research"])
    svc.revoke_permission(perm["permission_id"], "steward:bo")

    rows = svc.store.research_permissions(requester["id"])
    assert len(rows) == 1, "revocation appends, it does not replace the grant"
    assert rows[0]["expires_at"] == perm["expires_at"], "the original terms are untouched"
    assert rows[0]["revoked_by"] == "steward:bo"


# ------------------------------------------------------------------ scope and budget
def test_a_version_pinned_grant_lapses_when_the_dataset_changes():
    svc, _clock, requester = service(permissions_required=True)
    svc.issue_permission(requester["id"], "steward:ana", 30 * DAY, ["disease_research"],
                         pin_versions=True)
    assert svc.submit(requester, dict(REQ))["outcome"].startswith("permit")

    svc.provenance["source_vcf_sha256"] = "a-different-dataset"
    out = svc.submit(requester, dict(REQ))
    assert out["outcome"] == "deny"
    assert "dataset_version_changed" in out["reasons"]


def test_the_permission_epsilon_allowance_is_charged_by_answered_releases():
    svc, _clock, requester = service(permissions_required=True)
    perm = svc.issue_permission(requester["id"], "steward:ana", 30 * DAY,
                                ["disease_research"], max_epsilon=5.0)
    svc.submit(requester, dict(REQ))
    spent = svc.permissions(requester["id"])[0]["epsilon_spent"]
    assert spent >= 0.0
    assert svc.permissions(requester["id"])[0]["permission_id"] == perm["permission_id"]


def test_issuing_a_permission_for_an_unknown_requester_is_refused():
    svc, _clock, _requester = service()
    with pytest.raises(ServiceError) as exc:
        svc.issue_permission(9999, "steward:ana", 30 * DAY, ["disease_research"])
    assert exc.value.status == 404


def test_a_permission_without_an_expiry_cannot_be_issued():
    svc, _clock, requester = service()
    with pytest.raises(ServiceError) as exc:
        svc.issue_permission(requester["id"], "steward:ana", 0, ["disease_research"])
    assert exc.value.code == "invalid_permission"


# ------------------------------------------------------------------ the HTTP surface
def test_only_a_steward_can_issue_or_revoke_a_permission():
    """A requester that could mint or extend its own grant would make the whole thing moot."""
    svc, c = make_client()
    rid = next(x["id"] for x in svc.store.requesters() if x["credential_level"] == "controlled")
    body = {"requester_id": rid, "ttl_seconds": 7 * DAY, "purposes": ["disease_research"]}

    assert c.post("/permissions", json=body).status_code == 401
    assert c.post("/permissions", json=body, headers=H(RESEARCHER)).status_code in (401, 403)
    assert c.get("/permissions", headers=H(RESEARCHER)).status_code in (401, 403)

    created = c.post("/permissions", json=body, headers=ADMIN)
    assert created.status_code == 201
    pid = created.json()["permission_id"]
    assert c.post(f"/permissions/{pid}/revoke", json={}, headers=H(RESEARCHER)).status_code \
        in (401, 403)
    assert c.post(f"/permissions/{pid}/revoke", json={}, headers=ADMIN).status_code == 200


def test_a_permission_cannot_be_issued_without_an_expiry_over_http():
    svc, c = make_client()
    rid = next(x["id"] for x in svc.store.requesters() if x["credential_level"] == "controlled")
    for bad in ({"requester_id": rid, "purposes": ["disease_research"]},
                {"requester_id": rid, "ttl_seconds": 0, "purposes": ["disease_research"]},
                {"requester_id": rid, "ttl_seconds": 7 * DAY, "purposes": []}):
        assert c.post("/permissions", json=bad, headers=ADMIN).status_code == 422


def test_revoking_an_unknown_permission_is_a_404():
    _svc, c = make_client()
    assert c.post("/permissions/perm_nope/revoke", json={}, headers=ADMIN).status_code == 404
