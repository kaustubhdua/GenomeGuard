"""`make demo-relational`: the two-institution cumulative-disclosure walkthrough, narrated.

    python scripts/demo_relational.py [--base http://127.0.0.1:8000] [--json]

Prints the scenario as a readable story and checks every claim it makes. Exit code 0 means the
system still behaves the way the demonstration says it does -- so this doubles as a regression
gate: if the firewall ever stops catching withdrawal-induced differencing across a consortium,
this fails rather than quietly printing a story that is no longer true.

Needs a server in synthetic demo mode and GG_ADMIN_API_KEY, because the walkthrough names which
participant would be identified and that is steward-level detail. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
import urllib.error
import urllib.request

OK, BAD = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m"
DIM, BOLD, OFF = "\033[2m", "\033[1m", "\033[0m"
failures = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global failures
    failures += 0 if cond else 1
    print(f"  [{OK if cond else BAD}] {label}" + (f"  ({detail})" if detail else ""))


def wrap(text: str, indent: str = "    ") -> str:
    return textwrap.fill(text, width=94, initial_indent=indent, subsequent_indent=indent)


def fetch(base: str, admin: str) -> dict:
    req = urllib.request.Request(
        base + "/demo/relational-scenario?refresh=true",
        headers={"X-Admin-Key": admin, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        sys.exit(f"scenario unavailable ({e.code}): {e.read()[:300].decode(errors='replace')}")


def narrate(p: dict) -> None:
    print(f"\n{BOLD}GENOMEGUARD — RELATIONAL DISCLOSURE WALKTHROUGH{OFF}")
    print(wrap(p["headline"], "  "))
    print(f"\n{DIM}" + wrap(p["sandbox"]["note"], "  ") + OFF)

    print(f"\n{BOLD}The consortium{OFF}")
    for s in p["consortium"]["sites"]:
        print(f"    {s['site']}: {s['name']}")
    print(f"    shared organization: {p['consortium']['organization_id']}")

    for a in p["acts"]:
        verdict = a.get("outcome", "participant action")
        print(f"\n{BOLD}Act {a['act']} — day {a['day']} — {a['title']}{OFF}")
        print(f"    {a['actor']['name']}  [{verdict}]")
        print(wrap(a["narrative"]))
        if a.get("reasons"):
            print(f"    reasons: {', '.join(a['reasons'])}")

    a3 = next(a for a in p["acts"] if a["act"] == 3)
    told, seen = a3["requester_is_told"], a3["steward_sees"]

    print(f"\n{BOLD}The refusal, from both sides{OFF}")
    print(f"  {BOLD}What the requester is told{OFF}")
    print(f"    action: {told['action']}   people affected: {told['subjects_affected']}"
          f"   relatives affected: {told['relatives_affected']}")
    print(f"{DIM}" + wrap(told["explanation"]) + OFF)
    print(f"  {BOLD}What a steward sees{OFF}")
    print(f"    earlier approvals responsible: {', '.join(seen['earlier_releases_responsible'])}")
    print(f"    the request being refused:     {seen['this_request']}")
    for c in seen["participants_resolved"]:
        print(f"    participant {c['donor_id']}: genotype {c['resolution']:.0%} determined")
    print(f"    most-resolved before this request: {seen['prior_max_resolution']:.0%}"
          f"  ->  after: {seen['max_resolution']:.0%}")

    print(f"\n{BOLD}Why the existing defences allow it{OFF}")
    for d in p["why_existing_defences_miss_it"]:
        print(f"    {d['verdict']:>6}  {d['defence']}")
        print(f"{DIM}" + wrap(d["because"], "            ") + OFF)

    fam = p["family_exposure"]
    print(f"\n{BOLD}How the family is exposed{OFF}")
    print(wrap(fam["how_it_arises"]))
    for r in fam["exposed_without_being_queried"]:
        print(f"    participant {r['donor_id']}: {r['relationship']}, "
              f"{r['shared_dna']:.0%} shared DNA -> modelled exposure {r['exposure']:.0%}")
    print(f"{DIM}" + wrap(fam["caveat"]) + OFF)

    print(f"\n{BOLD}Limits of this demonstration{OFF}")
    for limit in p["limits"]:
        print(wrap("- " + limit))


def verify(p: dict) -> None:
    print(f"\n{BOLD}Checks{OFF}")
    acts = {a["act"]: a for a in p["acts"]}
    a1, a2, a3 = acts[1], acts[2], acts[3]
    seen = a3["steward_sees"]
    told = json.dumps(a3["requester_is_told"])

    check("ordinary research is answered", a1["outcome"].startswith("permit"),
          f"act 1 {a1['outcome']}, {a1['eligible_donors']} participants")
    check("the participant's withdrawal is honoured",
          a2["withdrawal"]["donor_id"] > 0, f"participant {a2['withdrawal']['donor_id']}")
    check("the identical later question is refused", a3["outcome"] == "deny", a3["outcome"])
    check("refused by the cumulative firewall, not the window monitor",
          "cumulative_disclosure_block" in a3["reasons"]
          and "differencing_guard" not in a3["reasons"], ", ".join(a3["reasons"]))
    check("both sites asked exactly the same question", a1["request"] == a3["request"])
    check("the withdrawn participant is the one resolved",
          a2["withdrawal"]["donor_id"] in [c["donor_id"] for c in seen["participants_resolved"]])
    check("their genotype is fully determined",
          max((c["resolution"] for c in seen["participants_resolved"]), default=0) >= 0.99)
    check("the refusal advances the disclosure",
          seen["max_resolution"] > seen["prior_max_resolution"],
          f"{seen['prior_max_resolution']:.2f} -> {seen['max_resolution']:.2f}")
    check("the steward is told which earlier approval caused it",
          bool(seen["earlier_releases_responsible"]),
          ", ".join(seen["earlier_releases_responsible"]))
    check("the refused request is not listed as its own cause",
          seen["this_request"] not in seen["earlier_releases_responsible"])
    check("the requester is not told who, or which partner query",
          not any(k in told for k in ("donor_id", "witness", "relatives_exposed", "max_resolution"))
          and str(a2["withdrawal"]["donor_id"]) not in told)
    check("relatives are exposed without having been queried",
          bool(p["family_exposure"]["exposed_without_being_queried"]),
          f"{len(p['family_exposure']['exposed_without_being_queried'])} people")
    check("no relative outside the recorded pedigree is exposed",
          {r["donor_id"] for r in p["family_exposure"]["exposed_without_being_queried"]}
          <= {r["relative_id"] for r in p["family_exposure"]["recorded_relatives"]})
    check("family exposure is presented as a modelled bound",
          "modelled upper bound" in p["family_exposure"]["caveat"])
    verdicts = {d["defence"]: d["verdict"] for d in p["why_existing_defences_miss_it"]}
    check("the weaker defences are reported as allowing it",
          [verdicts.get(k) for k in ("Role-based access control", "Per-query privacy checks",
                                     "Behavioural window monitor")] == ["allows"] * 3)
    check("the coalition assumption is disclosed as a limit",
          any("unaffiliated" in limit for limit in p["limits"]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--json", action="store_true", help="print the raw payload and exit")
    args = ap.parse_args()
    admin = os.environ.get("GG_ADMIN_API_KEY")
    if not admin:
        sys.exit("set GG_ADMIN_API_KEY: the walkthrough is steward-gated")

    payload = fetch(args.base, admin)
    if args.json:
        print(json.dumps(payload, indent=2))
        return
    narrate(payload)
    verify(payload)
    print("\n" + (f"{BOLD}WALKTHROUGH VERIFIED{OFF}" if not failures
                  else f"{BAD} {failures} claim(s) no longer hold"))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
