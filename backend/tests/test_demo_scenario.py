"""The scripted two-institution scenario must keep telling a true story.

A demonstration that drifts from what the system actually does is worse than no demonstration, so
these tests assert the claims the narrative makes: that the first answer really is permitted, that
the block really comes from the cumulative firewall rather than the window monitor, that the
witness really names the earlier release, and that the two audience views really differ.
"""

from __future__ import annotations

import json

from app.demo_scenario import GAP_DAYS, QUESTION, run_relational_scenario
from tests.helpers import ADMIN, RESEARCHER, H, make_client


def scenario():
    return run_relational_scenario(refresh=True)


# ------------------------------------------------------------------ the story holds
def test_the_first_question_is_genuinely_answered():
    """Act 1 must be a real permit: if ordinary research were refused there is nothing to show."""
    act = scenario()["acts"][0]
    assert act["outcome"].startswith("permit"), act["reasons"]
    assert act["eligible_donors"] > 100


def test_a_participant_withdraws_between_the_two_questions():
    act = scenario()["acts"][1]
    assert act["withdrawal"]["donor_id"] > 0
    assert act["withdrawal"]["recorded_relatives"] >= 1, \
        "the family part of the story needs the participant to have recorded relatives"


def test_the_identical_later_question_is_refused_by_the_cumulative_firewall():
    """Not by the window monitor: the whole point is that 90 days defeats a 15-minute window."""
    act = scenario()["acts"][2]
    assert act["outcome"] == "deny"
    assert "cumulative_disclosure_block" in act["reasons"]
    assert "differencing_guard" not in act["reasons"], \
        "the behavioural monitor must not be what catches this, or the scenario proves nothing"
    assert act["day"] == GAP_DAYS


def test_both_sites_ask_exactly_the_same_question():
    """If the two requests differed, the demonstration would be about the difference."""
    acts = scenario()["acts"]
    assert acts[0]["request"] == acts[2]["request"] == QUESTION


def test_the_participant_is_fully_resolved_by_the_two_answers():
    s = scenario()["acts"][2]["steward_sees"]
    assert s["participants_resolved"], "something must actually be identified"
    assert max(c["resolution"] for c in s["participants_resolved"]) >= 0.99
    assert s["prior_max_resolution"] < s["max_resolution"], \
        "the refused request must be what advances the disclosure, not something already known"


def test_the_withdrawn_participant_is_the_one_resolved():
    """The causal claim the narrative makes: honouring the withdrawal created the leak."""
    p = scenario()
    withdrawn = p["acts"][1]["withdrawal"]["donor_id"]
    resolved = [c["donor_id"] for c in p["acts"][2]["steward_sees"]["participants_resolved"]]
    assert withdrawn in resolved


def test_the_witness_names_the_earlier_release_and_separates_it_from_this_one():
    s = scenario()["acts"][2]["steward_sees"]
    assert s["earlier_releases_responsible"], "a steward must be told which approval caused this"
    assert s["this_request"] not in s["earlier_releases_responsible"], \
        "the request being refused is not one of the earlier approvals that caused it"


# ------------------------------------------------------------------ the two audiences
def test_the_requester_is_told_the_action_without_the_detail():
    act = scenario()["acts"][2]
    told = json.dumps(act["requester_is_told"])
    assert act["requester_is_told"]["action"] == "block"
    assert act["requester_is_told"]["subjects_affected"] >= 1
    # `cumulative_resolution_block` is a reason CODE and carries no figure, so the check is for
    # the keys that would actually leak: who, which releases, and how far resolved.
    for leak in ("donor_id", "relatives_exposed", "witness", "crossings", "max_resolution"):
        assert leak not in told, f"the requester view must not carry {leak}"
    withdrawn = scenario()["acts"][1]["withdrawal"]["donor_id"]
    assert str(withdrawn) not in told, "the resolved participant must not be nameable from it"


def test_the_steward_view_can_answer_who_and_because_of_what():
    s = scenario()["acts"][2]["steward_sees"]
    assert s["participants_resolved"] and s["earlier_releases_responsible"]
    assert s["measurements_considered"] >= 1


# ------------------------------------------------------------------ family exposure
def test_relatives_are_exposed_without_ever_having_been_queried():
    fam = scenario()["family_exposure"]
    assert fam["exposed_without_being_queried"], "the family-level point needs someone exposed"
    for r in fam["exposed_without_being_queried"]:
        assert r["donor_id"] != fam["withdrawn_participant"]
        assert 0.0 < r["exposure"] <= 1.0
        assert r["relationship"]


def test_exposed_relatives_come_only_from_the_recorded_pedigree():
    """No relative is invented: the brief's constraint, asserted rather than asserted-to."""
    fam = scenario()["family_exposure"]
    recorded = {r["relative_id"] for r in fam["recorded_relatives"]}
    exposed = {r["donor_id"] for r in fam["exposed_without_being_queried"]}
    assert exposed <= recorded, "exposure must not reach anyone outside the recorded pedigree"


def test_family_exposure_is_presented_as_a_modelled_bound():
    fam = scenario()["family_exposure"]
    assert "modelled upper bound" in fam["caveat"]
    assert "not a measured inference" in fam["caveat"]


# ------------------------------------------------------------------ honesty of the framing
def test_every_existing_defence_is_reported_with_its_real_verdict():
    rows = {d["defence"]: d["verdict"] for d in scenario()["why_existing_defences_miss_it"]}
    assert rows["Role-based access control"] == "allows"
    assert rows["Per-query privacy checks"] == "allows"
    assert rows["Behavioural window monitor"] == "allows"
    assert rows["Cumulative disclosure ledger"] == "blocks"


def test_the_coalition_assumption_is_disclosed_as_a_limit():
    """The two sites share an organization. The scenario must not hide that this is why."""
    limits = " ".join(scenario()["limits"])
    assert "organization_id" in limits
    assert "unaffiliated" in limits


def test_the_sandbox_is_isolated_and_says_so():
    p = scenario()
    assert p["sandbox"]["isolated"] is True
    assert "never touches the live demo database" in p["sandbox"]["note"]


def test_running_it_twice_tells_the_same_story():
    """A demo that only works once is not reproducible."""
    first, second = run_relational_scenario(refresh=True), run_relational_scenario(refresh=True)
    assert first["blocked"] is second["blocked"] is True
    assert ([a["outcome"] for a in first["acts"] if "outcome" in a]
            == [a["outcome"] for a in second["acts"] if "outcome" in a])


# ------------------------------------------------------------------ the HTTP surface
def test_the_scenario_is_steward_gated():
    """It names which participant is resolved, so it is not requester-visible."""
    _svc, c = make_client()
    assert c.get("/demo/relational-scenario").status_code == 401
    assert c.get("/demo/relational-scenario", headers=H(RESEARCHER)).status_code in (401, 403)
    ok = c.get("/demo/relational-scenario", headers=ADMIN)
    assert ok.status_code == 200
    assert ok.json()["blocked"] is True


def test_the_live_database_is_untouched_by_running_the_scenario():
    svc, c = make_client()
    before = len(svc.store.decisions())
    withdrawn_before = [d.id for d in svc.ds.donors if d.withdrawn]
    assert c.get("/demo/relational-scenario?refresh=true", headers=ADMIN).status_code == 200
    assert len(svc.store.decisions()) == before, "the scenario must not create live requests"
    assert [d.id for d in svc.ds.donors if d.withdrawn] == withdrawn_before, \
        "the scenario must not withdraw anybody's consent in the live database"
