"""The synthetic twin as a product feature, rather than as an algorithm.

test_twin.py pins the generator and its metrics. These pin the things that only matter once it is
wired into a service with real participants behind it: that consent decides who a twin may be
derived from, that a twin which reproduced someone is not handed over whatever the caller asked
for, that it is steward-only, and that generating one is recorded.
"""

from __future__ import annotations

import pytest

from app.service import ServiceError
from tests.helpers import ADMIN, RESEARCHER, H, make_client, make_service

SPEC = {"purpose": "disease_research", "mode": "marginal", "epsilon": None}


@pytest.fixture(scope="module")
def svc():
    return make_service()


# -------------------------------------------------------------------------------------- consent
def test_a_twin_is_built_only_from_donors_who_agreed_to_individual_level_use(svc):
    """The twin stands in for record-level access, so consent is checked at that level and not at
    the aggregate level a researcher's actual query would use.

    The two sets differ in both directions in this consent model -- a donor carrying the NAGR
    modifier permits individual use while refusing aggregate use -- so the test pins the twin to
    the record-level set rather than asserting one is a subset of the other.
    """
    from app.core.consent import ConsentRequest, eligible_cohort

    def cohort(level):
        return eligible_cohort(
            ConsentRequest("disease_research", None, False, level, None, {},
                           organization_is_nonprofit=True, demo_mode=True), svc.ds.donors)

    out = svc.synthetic_twin(SPEC)
    record_level, aggregate = cohort("record"), cohort("frequency")
    assert out["source"]["n_donors"] == len(record_level.donor_ids)
    # If the two agreed, this test would not show the level was doing any work.
    assert set(record_level.donor_ids) != set(aggregate.donor_ids)
    # And the gate must be excluding somebody, or it is not a gate.
    assert len(record_level.donor_ids) < len(svc.ds.donors)


def test_donors_whose_consent_blocks_individual_access_are_never_in_a_twin(svc):
    """A dataset-level policy permits aggregate research but cannot speak for one person's
    individual data, so those donors are out of a twin whatever else they allow."""
    from app.core.consent import ConsentRequest, eligible_cohort

    elig = eligible_cohort(
        ConsentRequest("disease_research", None, False, "record", None, {},
                       organization_is_nonprofit=True, demo_mode=True), svc.ds.donors)
    chosen = {d.id for d in svc.ds.donors if d.id in set(elig.donor_ids)}
    for d in svc.ds.donors:
        if (d.consent or {}).get("basis") == "dataset_policy":
            assert d.id not in chosen


def test_a_cohort_filter_narrows_the_twin(svc):
    everyone = svc.synthetic_twin(SPEC)
    one_pop = svc.synthetic_twin({**SPEC, "cohort_filter": {"population": "POP_A"}})
    assert one_pop["source"]["n_donors"] < everyone["source"]["n_donors"]
    assert one_pop["source"]["populations"] == ["POP_A"]


def test_a_cohort_too_small_to_hide_in_is_refused(svc):
    with pytest.raises(ServiceError) as e:
        svc.synthetic_twin({**SPEC, "cohort_filter": {"cohort_id": "no-such-cohort"}})
    assert e.value.code == "cohort_too_small"


# ------------------------------------------------------------------- the records are the payload
def test_records_are_withheld_unless_asked_for(svc):
    out = svc.synthetic_twin(SPEC)
    assert "records" not in out
    assert out["records_withheld"] is None


def test_records_are_returned_when_the_twin_is_clean(svc):
    out = svc.synthetic_twin({**SPEC, "n_records": 40, "include_records": True})
    assert out["records_withheld"] is None
    assert len(out["records"]) == 40


def test_a_twin_that_copied_a_real_person_is_not_handed_over(svc):
    """The control that matters here. A block size spanning the genome makes every record a real
    participant's genotype; asking for the records must not get them, whatever the caller said."""
    out = svc.synthetic_twin({"purpose": "disease_research", "mode": "blocks",
                              "block_size": svc.ds.n_variants, "include_records": True})
    assert out["reidentification"]["exact_copies"] > 0
    assert "records" not in out
    assert "not synthetic data" in out["records_withheld"]


def test_the_refusal_says_how_to_get_a_usable_twin(svc):
    out = svc.synthetic_twin({"purpose": "disease_research", "mode": "blocks",
                              "block_size": svc.ds.n_variants, "include_records": True})
    assert "block_size" in out["records_withheld"]


# ---------------------------------------------------------------------------------------- audit
def test_generating_a_twin_is_recorded_with_its_risk(svc):
    svc.synthetic_twin({**SPEC, "seed": 4242})
    entry = next(e for e in reversed(svc.audit.entries())
                 if e["action"] == "twin.generated" and e["payload"]["config"]["seed"] == 4242)
    d = entry["payload"]
    assert d["eligible_donors"] > 0
    assert "membership_auc" in d and "memorisation" in d
    assert d["records_returned"] is False


def test_the_audit_entry_names_no_participant(svc):
    """The twin is derived from identifiable people; the log of having built one must not be."""
    svc.synthetic_twin({**SPEC, "seed": 909})
    entry = next(e for e in reversed(svc.audit.entries())
                 if e["action"] == "twin.generated" and e["payload"]["config"]["seed"] == 909)
    # A whitelist, not a substring search: anything new that appears in this payload has to be
    # looked at deliberately rather than slipping past a grep for "donor".
    assert set(entry["payload"]) == {
        "config", "eligible_donors", "purpose", "cohort_filter", "exact_copies",
        "memorisation", "membership_auc", "task_utility_retained", "records_returned",
    }
    assert isinstance(entry["payload"]["eligible_donors"], int)  # a count, not a list of ids


# ------------------------------------------------------------------------------- bad input
@pytest.mark.parametrize("spec, code", [
    ({"purpose": "nonsense"}, "invalid_request"),
    ({"purpose": "disease_research", "mode": "wishful"}, "invalid_request"),
    ({"purpose": "disease_research", "mode": "blocks", "epsilon": 1.0}, "invalid_request"),
    ({"purpose": "disease_research", "block_size": 0}, "invalid_request"),
    ({"purpose": "disease_research", "epsilon": -1}, "invalid_request"),
    ({"purpose": "disease_research", "cohort_filter": "everyone"}, "invalid_request"),
])
def test_bad_specs_are_refused(svc, spec, code):
    with pytest.raises(ServiceError) as e:
        svc.synthetic_twin(spec)
    assert e.value.code == code


# ----------------------------------------------------------------------------------------- HTTP
def test_only_a_steward_can_build_a_twin():
    _, c = make_client()
    assert c.post("/twin", json=SPEC, headers=ADMIN).status_code == 200
    assert c.post("/twin", json=SPEC, headers=H(RESEARCHER)).status_code == 401
    assert c.post("/twin", json=SPEC).status_code == 401


def test_the_endpoint_returns_the_figures_and_the_limits():
    _, c = make_client()
    body = c.post("/twin", json=SPEC, headers=ADMIN).json()
    assert body["utility"]["task_utility_retained"] is not None
    assert body["membership"]["auc"] >= 0.0
    assert len(body["limits"]) >= 2
    assert "not anonymous" in " ".join(body["limits"]).lower()
    assert "differential_privacy" in body
