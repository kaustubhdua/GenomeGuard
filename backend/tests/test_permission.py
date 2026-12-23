"""Tests for self-expiring research permissions (app.core.permission).

Time is passed in, so expiry is tested by arithmetic rather than by sleeping.
"""

from __future__ import annotations

import pytest

from app.core.permission import (
    DATA_LEVELS,
    REASON_TEXT,
    PermissionDecision,
    ResearchPermission,
    authorize,
    new_permission,
)

HOUR = 3600.0
DAY = 24 * HOUR
T0 = 1_000_000.0

REQ = {"purpose": "disease_research", "disease": "diabetes", "data_level": "frequency",
       "cohort_filter": {}}


def perm(**kw) -> ResearchPermission:
    base = dict(permission_id="p1", requester_id=1, issued_by="steward:ana", issued_at=T0,
                ttl_seconds=30 * DAY, purposes=["disease_research"])
    base.update(kw)
    return new_permission(**base)


# --------------------------------------------------------------------- construction
def test_a_permission_must_expire():
    with pytest.raises(ValueError, match="positive lifetime"):
        perm(ttl_seconds=0)
    with pytest.raises(ValueError, match="expire after it is issued"):
        ResearchPermission("p", 1, "s", issued_at=T0, expires_at=T0,
                           purposes=frozenset({"disease_research"}))


def test_a_permission_must_name_a_purpose():
    with pytest.raises(ValueError, match="at least one purpose"):
        perm(purposes=[])


def test_unknown_data_level_is_rejected():
    with pytest.raises(ValueError, match="unknown data level"):
        perm(max_data_level="genome")


def test_ttl_sets_the_expiry():
    p = perm(ttl_seconds=7 * DAY)
    assert p.expires_at == T0 + 7 * DAY
    assert p.seconds_remaining(T0) == 7 * DAY
    assert p.seconds_remaining(T0 + 8 * DAY) == 0.0


# --------------------------------------------------------------------- expiry
def test_a_permission_covers_a_request_while_it_is_live():
    ok, reason = perm().covers(REQ, T0 + DAY)
    assert (ok, reason) == (True, "permitted")


def test_a_permission_stops_covering_the_same_request_once_it_expires():
    p = perm(ttl_seconds=7 * DAY)
    assert p.covers(REQ, T0 + 6 * DAY)[0] is True
    assert p.covers(REQ, T0 + 7 * DAY) == (False, "expired")
    assert p.covers(REQ, T0 + 400 * DAY) == (False, "expired")


def test_expiry_boundary_is_exclusive():
    p = perm(ttl_seconds=DAY)
    assert p.covers(REQ, T0 + DAY - 0.001)[0] is True
    assert p.covers(REQ, T0 + DAY)[1] == "expired"


def test_not_before_delays_activation():
    p = perm(not_before=T0 + DAY)
    assert p.covers(REQ, T0) == (False, "not_yet_valid")
    assert p.covers(REQ, T0 + DAY)[0] is True


def test_active_at_tracks_the_window():
    p = perm(ttl_seconds=DAY, not_before=T0 + HOUR)
    assert p.active_at(T0) is False
    assert p.active_at(T0 + 2 * HOUR) is True
    assert p.active_at(T0 + 2 * DAY) is False


# --------------------------------------------------------------------- scope
def test_purpose_outside_the_grant_is_refused():
    assert perm().covers({**REQ, "purpose": "methods_development"},
                         T0 + DAY) == (False, "purpose_not_permitted")


def test_disease_scope_restricts_and_none_means_unrestricted():
    scoped = perm(diseases=["diabetes"])
    assert scoped.covers(REQ, T0 + DAY)[0] is True
    assert scoped.covers({**REQ, "disease": "cancer"},
                         T0 + DAY) == (False, "disease_not_permitted")
    assert perm().covers({**REQ, "disease": "cancer"}, T0 + DAY)[0] is True


def test_data_level_is_capped_by_the_grant():
    p = perm(max_data_level="count")
    assert p.covers({**REQ, "data_level": "boolean"}, T0 + DAY)[0] is True
    assert p.covers({**REQ, "data_level": "count"}, T0 + DAY)[0] is True
    assert p.covers({**REQ, "data_level": "frequency"},
                    T0 + DAY) == (False, "data_level_exceeds_scope")
    assert p.covers({**REQ, "data_level": "record"},
                    T0 + DAY) == (False, "data_level_exceeds_scope")


def test_data_levels_are_ordered_coarse_to_fine():
    assert DATA_LEVELS == ("boolean", "count", "frequency", "record")


def test_cohort_scope_refuses_an_unscoped_request():
    """A grant for named cohorts does not cover 'everything'."""
    p = perm(cohort_ids=["DIABETES-STUDY"])
    assert p.covers({**REQ, "cohort_filter": {"cohort_id": "DIABETES-STUDY"}}, T0 + DAY)[0] is True
    assert p.covers({**REQ, "cohort_filter": {}}, T0 + DAY) == (False, "cohort_out_of_scope")
    assert p.covers({**REQ, "cohort_filter": {"cohort_id": "OTHER"}},
                    T0 + DAY) == (False, "cohort_out_of_scope")


def test_population_scope_behaves_the_same_way():
    p = perm(populations=["POP_A"])
    assert p.covers({**REQ, "cohort_filter": {"population": "POP_A"}}, T0 + DAY)[0] is True
    assert p.covers({**REQ, "cohort_filter": {"population": "POP_B"}},
                    T0 + DAY) == (False, "cohort_out_of_scope")


# --------------------------------------------------------------------- version pinning
def test_dataset_and_policy_versions_are_pinned():
    p = perm(dataset_version="sha-dataset", policy_version="sha-policy")
    assert p.covers(REQ, T0 + DAY, dataset_version="sha-dataset",
                    policy_version="sha-policy")[0] is True
    assert p.covers(REQ, T0 + DAY, dataset_version="sha-OTHER",
                    policy_version="sha-policy") == (False, "dataset_version_changed")
    assert p.covers(REQ, T0 + DAY, dataset_version="sha-dataset",
                    policy_version="sha-OTHER") == (False, "policy_version_changed")


def test_unpinned_versions_are_not_checked():
    assert perm().covers(REQ, T0 + DAY, dataset_version="anything")[0] is True


# --------------------------------------------------------------------- epsilon allowance
def test_epsilon_allowance_is_enforced_and_drawn_down():
    p = perm(max_epsilon=1.0)
    assert p.epsilon_remaining() == 1.0
    assert p.covers(REQ, T0 + DAY, epsilon=0.5)[0] is True
    assert p.covers(REQ, T0 + DAY, epsilon=1.5) == (False, "epsilon_scope_exhausted")

    spent = p.charge(0.6)
    assert spent.epsilon_remaining() == pytest.approx(0.4)
    assert spent.covers(REQ, T0 + DAY, epsilon=0.5) == (False, "epsilon_scope_exhausted")
    assert p.epsilon_spent == 0.0, "charging returns a new value and never mutates"


def test_charging_past_the_allowance_is_refused():
    with pytest.raises(ValueError, match="allowance exceeded"):
        perm(max_epsilon=0.5).charge(0.6)
    with pytest.raises(ValueError, match="negative"):
        perm().charge(-1.0)


def test_no_allowance_means_unrestricted_on_that_axis():
    p = perm()
    assert p.epsilon_remaining() is None
    assert p.covers(REQ, T0 + DAY, epsilon=99.0)[0] is True


# --------------------------------------------------------------------- revocation
def test_revocation_beats_every_other_rule():
    p = perm().revoke(T0 + HOUR, "steward:ana", "ethics approval withdrawn")
    assert p.revoked is True
    assert p.covers(REQ, T0 + DAY) == (False, "revoked")
    # even a request that is otherwise perfectly in scope and still inside the window
    assert p.covers(REQ, T0 + HOUR + 1) == (False, "revoked")
    assert p.active_at(T0 + HOUR + 1) is False


def test_revocation_is_immutable_and_records_who_and_why():
    original = perm()
    revoked = original.revoke(T0 + HOUR, "steward:ana", "ethics approval withdrawn")
    assert original.revoked is False, "the original value is never edited"
    assert revoked.revoked_by == "steward:ana"
    assert revoked.revocation_reason == "ethics approval withdrawn"
    assert revoked.revoked_at == T0 + HOUR
    assert revoked.revoke(T0 + 2 * HOUR, "steward:bo") is revoked, "re-revoking is a no-op"


# --------------------------------------------------------------------- authorize()
def test_no_permissions_is_never_a_silent_allow():
    d = authorize([], REQ, T0)
    assert d.allowed is False
    assert d.reason == "no_active_permission"
    assert d.considered == 0


def test_authorize_picks_a_covering_permission():
    d = authorize([perm()], REQ, T0 + DAY)
    assert d.allowed is True
    assert d.permission_id == "p1"
    assert d.seconds_remaining == pytest.approx(29 * DAY)


def test_authorize_prefers_the_soonest_expiring_applicable_grant():
    short = perm(permission_id="short", ttl_seconds=2 * DAY)
    long = perm(permission_id="long", ttl_seconds=100 * DAY)
    d = authorize([long, short], REQ, T0 + HOUR)
    assert d.permission_id == "short", "spend the grant that lapses first"


def test_authorize_skips_expired_and_revoked_grants_for_a_live_one():
    expired = perm(permission_id="expired", ttl_seconds=HOUR)
    revoked = perm(permission_id="revoked").revoke(T0, "steward:ana")
    live = perm(permission_id="live", ttl_seconds=90 * DAY)
    d = authorize([expired, revoked, live], REQ, T0 + DAY)
    assert d.allowed is True and d.permission_id == "live"


def test_authorize_reports_the_earliest_rule_any_grant_tripped_on():
    """With nothing covering the request, the refusal names one informative reason."""
    expired = perm(permission_id="expired", ttl_seconds=HOUR)
    wrong_purpose = perm(permission_id="wrong", ttl_seconds=90 * DAY)
    d = authorize([wrong_purpose, expired], {**REQ, "purpose": "methods_development"}, T0 + DAY)
    assert d.allowed is False
    assert d.reason == "expired"  # earlier in the documented rule order than purpose
    assert sorted(d.per_permission) == [("expired", "expired"),
                                        ("wrong", "purpose_not_permitted")]
    assert d.considered == 2


def test_every_reason_code_has_text():
    for reason in ("revoked", "not_yet_valid", "expired", "purpose_not_permitted",
                   "disease_not_permitted", "data_level_exceeds_scope", "cohort_out_of_scope",
                   "dataset_version_changed", "policy_version_changed",
                   "epsilon_scope_exhausted", "no_active_permission"):
        assert REASON_TEXT[reason]
        assert PermissionDecision(False, reason).reason_text == REASON_TEXT[reason]


# --------------------------------------------------------------------- serialisation
def test_json_round_trip_preserves_every_field():
    p = perm(diseases=["diabetes"], cohort_ids=["C1"], populations=["POP_A"],
             dataset_version="dv", policy_version="pv", max_epsilon=2.0,
             not_before=T0, organization_id="org-1", note="ethics ref 42").charge(0.25)
    back = ResearchPermission.from_json(p.to_json())
    assert back == p


def test_json_includes_live_state_when_a_time_is_given():
    blob = perm(ttl_seconds=2 * DAY).to_json(now=T0 + DAY)
    assert blob["active"] is True
    assert blob["seconds_remaining"] == pytest.approx(DAY)
    assert "active" not in perm().to_json()
