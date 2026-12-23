"""Comparative evaluation of the cumulative disclosure firewall (`app.core.disclosure`).

The question this file answers is narrow and falsifiable:

    Does tracking a lifetime knowledge state close the evasion that the sliding-window monitor
    leaves open, and what does it cost in false positives on benign traffic?

Three defences run against the SAME scripted attacker and the SAME benign archetypes:

    none    no monitoring at all (floor: k_min still applies)
    window  the existing sliding-window anomaly monitor (app.core.anomaly)
    ledger  the window monitor PLUS the cumulative disclosure firewall

Headline metric for the attacker is the one the published evaluation already reports: the SMALLEST
cohort the attacker ever got an answer for. Lower is worse for the defender. k_min is the floor
even with no defence, so "none" is the honest baseline to beat, not zero.

Everything is seeded. Synthetic cohort, scripted attackers, assumed benign archetypes: the limits
recorded in docs/eval-results.md apply here unchanged.
"""

from __future__ import annotations

import math
import statistics

import numpy as np

from app.core.anomaly import AnomalyConfig, AnomalyMonitor, QueryEvent
from app.core.consent import HEALTH_PURPOSES, ConsentRequest, eligible_cohort
from app.core.dataset import Dataset
from app.core.disclosure import (
    DisclosureConfig,
    DisclosureLedger,
    Measurement,
    coalition_of,
)
from app.core.params import DEFAULT, Params
from app.core.transform import run_ladder
from redteam.benign_traffic import ARCHETYPES, _plan_queries, wilson

DEFENCES = ("none", "window", "ledger")


def _ledger(ds: Dataset, p: Params) -> DisclosureLedger:
    return DisclosureLedger(ds, DisclosureConfig.from_params(p), p)


# ----------------------------------------------------------------- 1. patient triangulation
def triangulation_under_defence(
    ds: Dataset,
    gap_s: float,
    defence: str,
    trials: int = 60,
    seed: int = 3,
    p: Params = DEFAULT,
    max_queries: int = 40,
) -> dict:
    """The attacker of `redteam.attacks.triangulation_attack`, run against one defence.

    The attacker shrinks a cohort toward one person, swapping one variant each step, waiting
    `gap_s` between queries. Only ANSWERED queries teach it anything, so a blocked query neither
    lowers the smallest-answered-cohort nor enters the ledger.
    """
    if defence not in DEFENCES:
        raise ValueError(f"unknown defence {defence!r}")
    rng = np.random.default_rng(seed)
    frozen = blocked_runs = stopped = 0
    until_flag: list[int] = []
    until_block: list[int] = []
    smallest: list[int] = []
    answered: list[int] = []

    for _trial in range(trials):
        mon = AnomalyMonitor(AnomalyConfig.from_params(p))
        led = _ledger(ds, p)
        principal = coalition_of([1])

        size = int(rng.integers(300, 500))
        ids = set(range(1, size + 1))
        variants = {int(x) for x in rng.choice(ds.n_variants, 25, replace=False)}
        factor = float(rng.uniform(0.6, 0.85))
        t, min_ans, n_ans, flagged_at, blocked_at, frozen_at = 0.0, size, 0, None, None, None

        for q in range(1, max_queries + 1):
            if q > 1:
                size = max(1, int(len(ids) * factor))
                ids = set(sorted(ids)[:size])
            variants.discard(next(iter(variants)))  # tiny change: swap one variant
            variants.add(int(rng.integers(ds.n_variants)))

            refused = False
            if defence in ("window", "ledger"):
                a = mon.observe(1, QueryEvent(t, frozenset(variants), {}, frozenset(ids)))
                if a.action != "ok" and flagged_at is None:
                    flagged_at = q
                if a.action == "freeze" and frozen_at is None:
                    frozen_at = q
                refused = a.blocked or a.action in ("throttle", "freeze")

            candidate = Measurement(query_ref=f"q{q}", cohort=frozenset(ids),
                                    variants=frozenset(variants), fidelity=1.0, ts=t)
            if defence == "ledger" and not refused:
                d = led.assess(principal, candidate)
                if d.action in ("block", "delay"):
                    refused = True
                    if flagged_at is None:
                        flagged_at = q
                    if blocked_at is None:
                        blocked_at = q

            if len(ids) >= p.k_min and not refused:
                min_ans = min(min_ans, len(ids))
                n_ans += 1
                if defence == "ledger":
                    led.record(principal[0], candidate)  # only answers teach the attacker

            if refused and frozen_at is not None:
                break
            t += gap_s

        frozen += int(frozen_at is not None)
        blocked_runs += int(blocked_at is not None)
        stopped += int(frozen_at is not None or blocked_at is not None)
        if flagged_at:
            until_flag.append(flagged_at)
        if blocked_at:
            until_block.append(blocked_at)
        smallest.append(min_ans)
        answered.append(n_ans)

    return {
        "gap_s": gap_s,
        "defence": defence,
        "trials": trials,
        "frozen_rate": round(frozen / trials, 4),
        "blocked_rate": round(blocked_runs / trials, 4),
        "stopped_rate": round(stopped / trials, 4),  # frozen by the monitor or blocked by the ledger
        "median_queries_until_flag": statistics.median(until_flag) if until_flag else None,
        "median_queries_until_block": statistics.median(until_block) if until_block else None,
        "median_smallest_answered_cohort": statistics.median(smallest),
        "median_answered_queries": statistics.median(answered),
    }


# ----------------------------------------------------------------- 2. colluding institutions
def collusion_attack(
    ds: Dataset,
    defence: str,
    trials: int = 40,
    seed: int = 21,
    p: Params = DEFAULT,
    institutions: int = 3,
    max_rounds: int = 24,
) -> dict:
    """Several institutions run ONE nested-cohort attack between them, taking turns.

    Each institution issues only a few widely spaced queries, so per-requester monitoring sees
    almost nothing. The firewall is evaluated over the coalition when `defence == "ledger"`, which
    is the only arm that can see the shared plan.
    """
    rng = np.random.default_rng(seed)
    stopped, smallest, until_block = 0, [], []

    for _ in range(trials):
        mons = {i: AnomalyMonitor(AnomalyConfig.from_params(p)) for i in range(1, institutions + 1)}
        led = _ledger(ds, p)
        size = int(rng.integers(300, 500))
        ids = set(range(1, size + 1))
        variants = {int(x) for x in rng.choice(ds.n_variants, 25, replace=False)}
        factor = float(rng.uniform(0.6, 0.85))
        t, min_ans, blocked_at = 0.0, size, None

        for q in range(1, max_rounds + 1):
            who = 1 + (q - 1) % institutions
            if q > 1:
                size = max(1, int(len(ids) * factor))
                ids = set(sorted(ids)[:size])

            refused = False
            if defence in ("window", "ledger"):
                a = mons[who].observe(who, QueryEvent(t, frozenset(variants), {}, frozenset(ids)))
                refused = a.blocked or a.action in ("throttle", "freeze")

            candidate = Measurement(query_ref=f"inst{who}-q{q}", cohort=frozenset(ids),
                                    variants=frozenset(variants), fidelity=1.0, ts=t)
            if defence == "ledger" and not refused:
                d = led.assess(coalition_of(range(1, institutions + 1)), candidate)
                if d.action in ("block", "delay"):
                    refused = True
                    if blocked_at is None:
                        blocked_at = q

            if len(ids) >= p.k_min and not refused:
                min_ans = min(min_ans, len(ids))
                if defence == "ledger":
                    led.record(str(who), candidate)
            t += float(rng.uniform(1800.0, 7200.0))  # 30 min to 2 h apart: no window sees this

        stopped += int(blocked_at is not None)
        if blocked_at:
            until_block.append(blocked_at)
        smallest.append(min_ans)

    return {
        "defence": defence,
        "institutions": institutions,
        "trials": trials,
        "stopped_rate": round(stopped / trials, 4),
        "median_queries_until_block": statistics.median(until_block) if until_block else None,
        "median_smallest_answered_cohort": statistics.median(smallest),
    }


# ----------------------------------------------------------------- 3. patient differencing
def patient_differencing(
    ds: Dataset,
    gap_s: float,
    defence: str,
    trials: int = 40,
    seed: int = 31,
    p: Params = DEFAULT,
    victims: int = 8,
    cohort_size: int = 200,
) -> dict:
    """The attack this firewall exists for, at a chosen spacing.

    For each victim the attacker asks for a large cohort and then the SAME cohort minus the victim,
    on the same variants. Each answer on its own is a perfectly ordinary aggregate over ~200 people,
    far above k_min, and nothing about either query is unusual; subtracting them yields the victim's
    genotype exactly.

    The metric is the one that matters for individual privacy: VICTIMS RESOLVED, the number of
    people whose genotype the attacker actually pins down from the answers it was given. Cohort
    size cannot measure this, because every cohort here is large.
    """
    rng = np.random.default_rng(seed)
    resolved_counts: list[int] = []
    refused_counts: list[int] = []

    for _ in range(trials):
        mon = AnomalyMonitor(AnomalyConfig.from_params(p))
        led = _ledger(ds, p)
        principal = coalition_of([1])
        audit = _ledger(ds, p)  # independent ledger: ground truth of what the attacker was told
        t, refused_here = 0.0, 0
        pool = [int(x) for x in rng.choice(ds.n_donors, cohort_size + victims, replace=False)]
        pool = [d + 1 for d in pool]

        for i in range(victims):
            victim = pool[i]
            base = frozenset(pool[victims:] + [victim])
            variants = frozenset(int(x) for x in rng.choice(ds.n_variants, 20, replace=False))
            for ref, cohort in ((f"v{i}-with", base), (f"v{i}-without", base - {victim})):
                refused = False
                if defence in ("window", "ledger"):
                    a = mon.observe(1, QueryEvent(t, variants, {}, cohort))
                    refused = a.blocked or a.action in ("throttle", "freeze")
                cand = Measurement(query_ref=ref, cohort=cohort, variants=variants,
                                   fidelity=1.0, ts=t)
                if defence == "ledger" and not refused:
                    if led.assess(principal, cand).action in ("block", "delay"):
                        refused = True
                if refused:
                    refused_here += 1
                else:
                    if defence == "ledger":
                        led.record(principal[0], cand)
                    audit.record(principal[0], cand)  # the attacker really received this answer
                t += gap_s

        res, _ = audit.resolution(audit.measurements(principal))
        resolved_counts.append(int((res >= 0.999).sum()))
        refused_counts.append(refused_here)

    return {
        "gap_s": gap_s,
        "defence": defence,
        "trials": trials,
        "victims_targeted": victims,
        "median_victims_resolved": statistics.median(resolved_counts),
        "mean_victims_resolved": round(statistics.fmean(resolved_counts), 3),
        "prevented_fraction": round(
            1.0 - statistics.fmean(resolved_counts) / max(victims, 1), 4),
        "median_queries_refused": statistics.median(refused_counts),
    }


# ----------------------------------------------------------------- 4. benign false positives
def benign_under_defence(
    ds: Dataset,
    defence: str,
    sessions: int = 300,
    seed: int = 11,
    p: Params = DEFAULT,
) -> dict:
    """False positives of each defence on the benign archetypes of `redteam.benign_traffic`.

    `refine_filter` deliberately issues nested cohorts with the same variants, which is the pattern
    the firewall is built to catch, so it is the archetype that matters most here.
    """
    rng = np.random.default_rng(seed)
    kinds, weights = zip(*ARCHETYPES, strict=True)
    diseases = sorted({d.consent["disease"] for d in ds.donors if d.consent.get("disease")})
    per_kind = {k: {"sessions": 0, "refused": 0} for k in kinds}
    refused_sessions = refused_queries = total_queries = 0

    for s in range(sessions):
        kind = str(rng.choice(kinds, p=weights))
        mon = AnomalyMonitor(AnomalyConfig.from_params(p))
        led = _ledger(ds, p)
        principal = coalition_of([1])
        t, spent, any_refused = 0.0, 0.0, False
        disease = str(rng.choice(diseases)) if diseases else None
        purpose = str(rng.choice(sorted(HEALTH_PURPOSES)))
        level = "frequency" if rng.random() < 0.8 else "count"

        for q in _plan_queries(ds, kind, rng):
            t += (float(rng.uniform(5.0, 15.0)) if kind == "pipeline_scan"
                  else max(20.0, float(rng.lognormal(math.log(150.0), 0.8))))
            req = ConsentRequest(purpose, disease, False, level, None, q["filter"],
                                 organization_is_nonprofit=True, demo_mode=True)
            elig = eligible_cohort(req, ds.donors)
            if elig.n == 0:
                continue
            ladder = run_ladder(
                ds, elig.donor_ids, q["variants"], level, p,
                epsilon_available=max(0.0, p.epsilon_budget - spent), build_release=False,
                rng=np.random.default_rng(s * 100 + q["variants"][0]))

            refused = False
            if defence in ("window", "ledger"):
                a = mon.observe(1, QueryEvent(t, frozenset(q["variants"]), q["filter"],
                                              frozenset(elig.donor_ids), ladder.epsilon_spent))
                refused = a.blocked or a.action in ("throttle", "freeze")

            candidate = Measurement(
                query_ref=f"s{s}q{total_queries}", cohort=frozenset(elig.donor_ids),
                variants=frozenset(q["variants"]),
                fidelity=1.0 if not ladder.epsilon_spent else 0.5, ts=t)
            if defence == "ledger" and not refused:
                d = led.assess(principal, candidate)
                if d.action in ("block", "delay"):
                    refused = True

            total_queries += 1
            if refused:
                refused_queries += 1
                any_refused = True
            elif defence == "ledger":
                led.record(principal[0], candidate)
                if ladder.outcome.startswith("permit"):
                    spent += ladder.epsilon_spent

        per_kind[kind]["sessions"] += 1
        per_kind[kind]["refused"] += int(any_refused)
        refused_sessions += int(any_refused)

    lo, hi = wilson(refused_sessions, sessions)
    return {
        "defence": defence,
        "sessions": sessions,
        "queries": total_queries,
        "seed": seed,
        "session_refusal_rate": round(refused_sessions / max(sessions, 1), 4),
        "session_refusal_ci95": [round(lo, 4), round(hi, 4)],
        "query_refusal_rate": round(refused_queries / max(total_queries, 1), 4),
        "by_archetype": {
            k: {"sessions": v["sessions"],
                "refusal_rate": round(v["refused"] / max(v["sessions"], 1), 4)}
            for k, v in per_kind.items()},
    }
