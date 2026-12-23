"""The two-institution relational disclosure scenario (section 7.10).

A scripted walkthrough of the one thing GenomeGuard does that per-query access control cannot:
notice that two individually reasonable answers, months apart and to two different accounts,
subtract to one participant's genotype.

WHY THIS SCENARIO
-----------------
The scenario is **withdrawal-induced differencing**, and it was chosen because every step of it is
real. No measurement is injected into the ledger and no cohort is hand-built to make the point:

  1. Thornbury Institute asks a legitimate cohort-frequency question. It is answered.
  2. A participant exercises their right to withdraw. GenomeGuard honours it: they leave the
     eligible cohort, as consent withdrawal is supposed to work.
  3. Ninety days later Calder Genomics Unit, a partner site in the same consortium, asks the
     SAME legitimate question. On its own it is just as reasonable as the first.

But the second answer is computed over the first cohort minus exactly one person, so the
difference between the two answers *is* that person's genotype. Honouring the withdrawal is what
created the leak. Nothing in either request looks wrong, which is the point: this cannot be caught
by inspecting requests, only by tracking what has already been answered.

Three existing defences let it through, and the scenario reports each honestly:

  * **Role-based access control** -- both requesters are properly credentialed throughout.
  * **Per-query privacy checks** -- each cohort is far above `k_min`; neither answer is disclosive.
  * **The behavioural window monitor** -- 90 days is far outside its fifteen-minute memory, and its
    differencing rule is pairwise over recent events, not over everything ever released.

The disclosure ledger catches it because it stores knowledge rather than behaviour, never expires,
and assesses the consortium's accounts jointly.

ISOLATION
---------
The scenario runs on its own in-memory synthetic cohort, built fresh and thrown away. It never
touches the live demo database, so it is repeatable and withdraws nobody's real consent. The
donors, families and institutions in it are fabricated.

WHAT IT RETURNS
---------------
Both audience views of the blocking assessment, explicitly labelled: what the requester is told
(an action and a count) and what a steward sees (which earlier releases created the risk, which
participant is resolved, and which relatives are exposed without ever having been queried). The
difference between those two payloads is itself part of the demonstration.
"""

from __future__ import annotations

from typing import Any

#: One consortium, two member sites. Shared `organization_id` is exactly why their knowledge is
#: pooled: see `limits` in the payload -- two unaffiliated institutions are assessed separately.
CONSORTIUM = "consortium:northgate-genomic-partnership"
SITES = (
    ("Thornbury Institute for Metabolic Research", "Site A"),
    ("Calder Genomics Unit", "Site B"),
)

#: The question both sites ask. Ordinary, publishable research: allele frequencies for common
#: variants in a consented diabetes cohort.
QUESTION: dict[str, Any] = {
    "purpose": "disease_research",
    "disease": "diabetes",
    "data_level": "frequency",
    "cohort_filter": {},
    "variant_filter": {"min_maf": 0.1, "limit": 10},
}

T0 = 1_700_000_000.0          # a fixed start, so the narrative reads the same every run
GAP_DAYS = 90
_CACHE: dict | None = None


def _sandbox():
    """A fresh, isolated synthetic service. Never the live demo database."""
    from app.config import Settings
    from app.service import bootstrap

    s = Settings()
    s.demo_mode = True
    s.db_path = ":memory:"
    s.n_donors, s.n_variants, s.n_families = 300, 300, 60
    return bootstrap(s)


def _actor(svc, index: int) -> dict:
    """A consortium member site, acting through a properly credentialed account."""
    row = dict(svc.store.requesters()[index])
    name, site = SITES[index]
    svc.store.x("UPDATE requesters SET name=?, institution=?, organization_id=? WHERE id=?",
                (name, name, CONSORTIUM, row["id"]))
    return {**row, "name": name, "institution": name, "site": site,
            "organization_id": CONSORTIUM}


def run_relational_scenario(refresh: bool = False) -> dict:
    """Run the scenario end to end and return the narrative. Cached; `refresh` rebuilds it."""
    global _CACHE
    if _CACHE is not None and not refresh:
        return _CACHE

    svc = _sandbox()
    svc.store.x("UPDATE requesters SET organization_id=? WHERE id IN (1,2)", (CONSORTIUM,))
    thornbury, calder = _actor(svc, 0), _actor(svc, 1)
    acts: list[dict] = []

    # -- Act 1 -------------------------------------------------------------------------------
    first = svc.submit(thornbury, dict(QUESTION), now=T0)
    eligible = int(first["risk"].get("consent", {}).get("eligible") or 0)
    acts.append({
        "act": 1,
        "title": "A legitimate question, legitimately answered",
        "day": 0,
        "actor": {"name": thornbury["name"], "site": thornbury["site"],
                  "tier": thornbury["credential_level"]},
        "request": dict(QUESTION),
        "request_id": first["id"],
        "outcome": first["outcome"],
        "reasons": list(first["reasons"]),
        "eligible_donors": eligible,
        "narrative": (
            f"{thornbury['name']} asks for allele frequencies across {eligible} consented "
            "participants. Every check agrees: the purpose is permitted, the cohort is far above "
            "the minimum, the answer is not disclosive. GenomeGuard answers it, and records "
            "exactly what it answered."),
    })

    # -- Act 2: a participant withdraws --------------------------------------------------------
    victim = next(d.id for i, d in enumerate(svc.ds.donors) if not d.withdrawn and i >= 5)
    svc.donor_set_withdrawn(victim, True)
    relatives = [
        {"relative_id": int(other), "relationship": str(rel), "shared_dna": round(float(sh), 4)}
        for other, rel, sh in svc.ds.relatives.get(victim, [])
    ]
    acts.append({
        "act": 2,
        "title": "A participant withdraws, and GenomeGuard honours it",
        "day": 1,
        "actor": {"name": f"Participant {victim}", "site": "—", "tier": "data subject"},
        "withdrawal": {"donor_id": int(victim), "recorded_relatives": len(relatives)},
        "narrative": (
            f"Participant {victim} withdraws consent. This is correct behaviour and GenomeGuard "
            "does exactly what it should: they leave the eligible cohort and are excluded from "
            "every future answer. Honouring the withdrawal is also what sets up the leak, because "
            "the cohort has now changed by exactly one person."),
    })

    # -- Act 3: the same question, from the partner site, 90 days later -------------------------
    later = T0 + GAP_DAYS * 86400
    second = svc.submit(calder, dict(QUESTION), now=later)
    private = svc.store.private(second["id"]) or {}
    assessment = private.get("disclosure", {}) or {}
    witness = list(assessment.get("witness", []))
    crossings = assessment.get("crossings", []) or []
    exposed = assessment.get("relatives_exposed", []) or []

    acts.append({
        "act": 3,
        "title": "The same question from a partner site, and the firewall refuses it",
        "day": GAP_DAYS,
        "actor": {"name": calder["name"], "site": calder["site"],
                  "tier": calder["credential_level"]},
        "request": dict(QUESTION),
        "request_id": second["id"],
        "outcome": second["outcome"],
        "reasons": list(second["reasons"]),
        "narrative": (
            f"{calder['name']} asks the identical question {GAP_DAYS} days later. Judged on its "
            "own it is exactly as reasonable as Act 1 and every per-query check passes again. But "
            "its cohort is Act 1's cohort minus one person, so the two answers subtract to that "
            "person's genotype. GenomeGuard refuses it and can say precisely why."),
        # The two audiences, side by side. The gap between them is part of the demonstration.
        "requester_is_told": second["risk"].get("cumulative_disclosure", {}),
        "steward_sees": {
            "earlier_releases_responsible": witness[:-1],
            "this_request": witness[-1] if witness else None,
            "participants_resolved": [
                {"donor_id": int(c["donor_id"]), "resolution": round(float(c["resolution"]), 4)}
                for c in crossings],
            "relatives_exposed": [
                {"donor_id": int(r["donor_id"]), "relationship": r.get("relation"),
                 "shared_dna": round(float(r.get("shared", 0.0)), 4),
                 "exposure": round(float(r["resolution"]), 4), "via": int(r.get("via") or 0)}
                for r in exposed],
            "max_resolution": round(float(assessment.get("max_resolution", 0.0)), 4),
            "prior_max_resolution": round(float(assessment.get("prior_max_resolution", 0.0)), 4),
            "measurements_considered": int(assessment.get("measurements_considered", 0)),
        },
    })

    blocked = second["outcome"] == "deny" and "cumulative_disclosure_block" in second["reasons"]
    payload = {
        "scenario": "withdrawal_differencing_across_a_consortium",
        "headline": (
            "Two properly credentialed sites asked the same reasonable question three months "
            "apart. Between them, one participant withdrew. The difference between the two "
            "answers is that participant's genotype."),
        "blocked": blocked,
        "consortium": {"organization_id": CONSORTIUM,
                       "sites": [{"name": n, "site": s} for n, s in SITES]},
        "sandbox": {
            "donors": int(svc.ds.n_donors), "variants": int(svc.ds.n_variants),
            "isolated": True,
            "note": ("Runs on its own in-memory synthetic cohort, built fresh and discarded. It "
                     "never touches the live demo database and withdraws nobody's real consent. "
                     "The donors, families and institutions here are fabricated."),
        },
        "acts": acts,
        "why_existing_defences_miss_it": [
            {"defence": "Role-based access control",
             "verdict": "allows",
             "because": "Both accounts are properly credentialed for this purpose and data level "
                        "at every step. Nothing about either identity is wrong."},
            {"defence": "Per-query privacy checks",
             "verdict": "allows",
             "because": f"Both cohorts are far above k_min ({svc.p.k_min}) and neither answer is "
                        "disclosive on its own. Judged individually, both are safe -- and that "
                        "judgement is correct."},
            {"defence": "Behavioural window monitor",
             "verdict": "allows",
             "because": f"The two requests are {GAP_DAYS} days apart, far outside its "
                        "fifteen-minute memory, and its differencing rule compares pairs of recent "
                        "events rather than everything ever released. Its state is also in-memory, "
                        "so a restart would have cleared it regardless."},
            {"defence": "Cumulative disclosure ledger",
             "verdict": "blocks",
             "because": "It stores what was answered rather than how the requester behaved, it "
                        "never expires, and it assesses the consortium's accounts as one "
                        "principal. The participant's genotype is fully determined by the two "
                        "answers together, so the second is refused."},
        ],
        "family_exposure": {
            "withdrawn_participant": int(victim),
            "recorded_relatives": relatives,
            "exposed_without_being_queried": [
                {"donor_id": int(r["donor_id"]), "relationship": r.get("relation"),
                 "shared_dna": round(float(r.get("shared", 0.0)), 4),
                 "exposure": round(float(r["resolution"]), 4)}
                for r in exposed],
            "how_it_arises": (
                "Nobody asked about these people and none of them consented to anything here. "
                "They are exposed because they are recorded relatives of a participant whose "
                "genotype the two answers determine, and inheritance is not a private fact: a "
                "grandparent shares about a quarter of their DNA with a grandchild. Withdrawing "
                "consent does not withdraw a relative's genome."),
            "caveat": (
                "Exposure here is a modelled upper bound from expected shared DNA in the recorded "
                "pedigree, not a measured inference and not a claim that any trait can be read "
                "off. No relationship is inferred: only relationships already recorded are "
                "traversed, and no genotype is asserted for any relative."),
        },
        "limits": [
            "The two sites share an `organization_id`, which is exactly why their knowledge is "
            "pooled. Two genuinely unaffiliated institutions would be assessed separately, and "
            "this scenario would not fire for them -- a documented limit of the coalition model, "
            "not an oversight.",
            "Blocking the third request does not unsay the first. What was answered stays "
            "answered, which is why the ledger treats released knowledge as permanent.",
            "The attacker model is someone who can solve the released linear system exactly. No "
            "external linkage data and no auxiliary database are modelled.",
            "Everything here is synthetic. No real participant, family or institution is "
            "represented, and no medical or genetic claim is made about any of them.",
        ],
    }
    _CACHE = payload
    return payload
