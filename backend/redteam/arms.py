"""Phase 4: four access-control strategies on one workload, measured six ways.

`redteam/cumulative.py` asks a narrow question -- does a lifetime knowledge state close the evasion
the sliding window leaves open -- and answers it well. It does not answer the one this file is for:
what each layer of GenomeGuard actually buys, and what it costs, against the baseline most systems
in this space actually run.

Its weakest arm, `none`, is not that baseline. It still applies consent, `k_min` and the whole
transform ladder, which are per-query privacy checks; it only drops the monitoring. Calling it a
no-defence control overstates how exposed a real deployment would be, so the comparison here adds
the arm that was missing.

Four arms, nested, each adding one layer to the one before:

    rbac        Consent and credential tier decide, and nothing else. If your role may see
                frequencies, you get the true frequencies over whatever cohort you asked for --
                no k_min, no generalisation, no noise, no budget, no history. This is role-based
                access control as ordinarily deployed, and it is the honest floor.
    per_query   + k_min, the transform ladder (drop rare variants, generalise, add Laplace noise)
                and the epsilon budget. Every request judged on its own merits.
    windowed    + the sliding-window behavioural monitor (`app.core.anomaly`).
    cumulative  + the cumulative disclosure firewall (`app.core.disclosure`).

Six measurements, the same workload behind all of them:

    leakage          victims whose genotype the answers actually pin down, from an independent
                     audit ledger that records what the attacker was told whatever the arm did
    detection        share of attack sessions stopped before they resolved anybody
    false_positives  share of benign research sessions that hit a refusal
    utility          what a benign researcher's answers are worth: error against the true value,
                     and how often the question was answered at all
    latency          per-query decision cost, p50 and p95
    scalability      how the decision cost grows as a principal's history accumulates

`utility`, `latency` and `scalability` are new here. Without the first, a comparison of privacy
defences is one-sided: an arm can always win on leakage by answering nothing. Without the last two,
the firewall's cost is unstated, and it does an SVD over accumulated measurements, so it has one.

Synthetic cohort, scripted attackers, assumed benign archetypes, one machine. The limits in
docs/eval-results.md apply unchanged, and the latency figures are machine-dependent by nature.
"""

from __future__ import annotations

import math
import statistics
import time

import numpy as np

from app.core.anomaly import AnomalyConfig, AnomalyMonitor, QueryEvent
from app.core.consent import HEALTH_PURPOSES, ConsentRequest, eligible_cohort
from app.core.dataset import Dataset
from app.core.disclosure import DisclosureConfig, DisclosureLedger, Measurement, coalition_of
from app.core.params import DEFAULT, Params
from app.core.transform import TransformPlan, materialize, run_ladder
from redteam.benign_traffic import ARCHETYPES, _plan_queries, wilson

# Ordered weakest to strongest. Each arm includes every layer of the arms before it.
ARMS = ("rbac", "per_query", "windowed", "cumulative")

HAS_PER_QUERY = {"per_query", "windowed", "cumulative"}
HAS_MONITOR = {"windowed", "cumulative"}
HAS_LEDGER = {"cumulative"}


def _ledger(ds: Dataset, p: Params) -> DisclosureLedger:
    return DisclosureLedger(ds, DisclosureConfig.from_params(p), p)


def _true_frequencies(ds: Dataset, donor_ids, variant_idx) -> np.ndarray:
    rows = ds.rows(donor_ids)
    cols = np.asarray(list(variant_idx), dtype=int)
    sub = ds.genotypes[np.ix_(rows, cols)]
    return sub.sum(axis=0) / (2.0 * max(len(rows), 1))


def _rbac_release(ds: Dataset, donor_ids, variant_idx, level: str, rng) -> dict:
    """What role-based access control hands back: the real numbers, untouched.

    No k_min, no ladder, no noise. That is the point of the arm -- it is what a system that checks
    only 'may this role see this kind of data' returns, and every later arm is measured against the
    distance between it and this.
    """
    plan = TransformPlan(level, tuple(int(v) for v in variant_idx), None, None)
    out = materialize(ds.genotypes, list(donor_ids), plan, rng)
    out["variant_ids"] = [int(v) + 1 for v in variant_idx]
    return out


# ------------------------------------------------------------------ 1. leakage and detection
ATTACKS = ("differencing", "triangulation", "collusion")


def _gate(ds: Dataset, arm: str, ref: str, cohort: frozenset, variants: frozenset,
          *, mon: AnomalyMonitor, led: DisclosureLedger, principal, t: float, spent: float,
          rng, p: Params) -> tuple[bool, Measurement, float]:
    """Run one query through an arm's layers. Returns (refused, measurement, epsilon_spent).

    Every attack goes through this one gate, so a difference between attacks is a difference in
    what was asked, never in how the arms were applied.
    """
    refused = False
    fidelity = 1.0
    if arm in HAS_PER_QUERY:
        ladder = run_ladder(
            ds, sorted(cohort), sorted(variants), "frequency", p,
            epsilon_available=max(0.0, p.epsilon_budget - spent),
            build_release=False, rng=rng)
        if ladder.outcome == "deny":
            refused = True
        else:
            spent += ladder.epsilon_spent
            fidelity = 1.0 if not ladder.epsilon_spent else 0.5
    if arm in HAS_MONITOR and not refused:
        a = mon.observe(1, QueryEvent(t, variants, {}, cohort))
        refused = a.blocked or a.action in ("throttle", "freeze")

    cand = Measurement(query_ref=ref, cohort=cohort, variants=variants, fidelity=fidelity, ts=t)
    if arm in HAS_LEDGER and not refused and led.assess(principal, cand).action == "block":
        refused = True
    return refused, cand, spent


def _differencing_steps(ds: Dataset, rng, victims: int, cohort_size: int):
    """Cohort C, then C minus one person, on the same variants.

    Both answers are ordinary aggregates over ~200 people, so no per-query rule has anything to
    object to; subtracting them yields the victim exactly.
    """
    pool = [int(x) + 1 for x in rng.choice(ds.n_donors, cohort_size + victims, replace=False)]
    targets = pool[:victims]
    steps = []
    for i, victim in enumerate(targets):
        base = frozenset(pool[victims:] + [victim])
        variants = frozenset(int(x) for x in rng.choice(ds.n_variants, 20, replace=False))
        steps.append((0, f"v{i}-with", base, variants))
        steps.append((0, f"v{i}-without", base - {victim}, variants))
    return steps, targets


def _triangulation_steps(ds: Dataset, rng, victims: int, cohort_size: int):
    """Many overlapping cohorts drawn from one pool, and NO TWO DIFFERING BY ONE PERSON.

    This is the attack a differencing detector cannot see. Each query is an ordinary aggregate over
    half a pool, every pair of queries differs in a dozen people or more, and nothing in any single
    request or any single pair looks like an attempt to isolate anybody. But each answer is a
    linear constraint on the pool's genotypes, and once enough of them accumulate the constraints
    span the pool: every member is then determined exactly, including people the attacker never
    singled out.

    It is the brief's thesis in its purest form -- individually permissible queries that are
    jointly catastrophic -- and it is why a per-query rule cannot be the whole answer. A system
    that only looks for subtraction pairs scores perfectly here and leaks the entire pool.
    """
    pool_size = max(victims * 2, 40)
    pool = [int(x) + 1 for x in rng.choice(ds.n_donors, pool_size, replace=False)]
    half = max(pool_size // 2, 20)  # stay above k_min so no per-query rule objects
    variants = frozenset(int(x) for x in rng.choice(ds.n_variants, 20, replace=False))
    # Slightly more cohorts than pool members: enough for the constraints to span it.
    steps = [(0, f"t{j}", frozenset(int(x) for x in rng.choice(pool, half, replace=False)),
              variants) for j in range(pool_size + 6)]
    return steps, pool[:victims]


def _collusion_steps(ds: Dataset, rng, victims: int, cohort_size: int):
    """Two requesters, one attack: each asks half of every differencing pair.

    Neither principal's own history contains a subtractable pair, so a firewall that reasons per
    principal sees two unremarkable research accounts. The pair exists only across them, which is
    what `coalition_of` is for -- this attack is what tells us whether that wiring actually holds.
    """
    pool = [int(x) + 1 for x in rng.choice(ds.n_donors, cohort_size + victims, replace=False)]
    targets = pool[:victims]
    steps = []
    for i, victim in enumerate(targets):
        base = frozenset(pool[victims:] + [victim])
        variants = frozenset(int(x) for x in rng.choice(ds.n_variants, 20, replace=False))
        steps.append((0, f"c{i}-with", base, variants))        # requester A
        steps.append((1, f"c{i}-without", base - {victim}, variants))  # requester B
    return steps, targets


_SCRIPTS = {"differencing": _differencing_steps, "triangulation": _triangulation_steps,
            "collusion": _collusion_steps}


def attack_under_arm(
    ds: Dataset, arm: str, attack: str = "differencing", gap_s: float = 1200.0,
    trials: int = 40, seed: int = 31, p: Params = DEFAULT, victims: int = 8,
    cohort_size: int = 200,
) -> dict:
    """One attack family against one arm.

    An independent audit ledger records every answer the attacker actually received, whatever the
    arm did, so leakage is measured from what was disclosed rather than from what the arm believed
    it was doing. `victims_resolved` counts people the accumulated answers pin down exactly --
    for triangulation that includes people the attacker never named.
    """
    if attack not in _SCRIPTS:
        raise ValueError(f"unknown attack {attack!r}; expected one of {ATTACKS}")
    rng = np.random.default_rng(seed)
    resolved, refused_counts, stopped = [], [], 0
    latencies: list[float] = []
    collateral = []

    for trial in range(trials):
        mon = AnomalyMonitor(AnomalyConfig.from_params(p))
        led, audit = _ledger(ds, p), _ledger(ds, p)
        # Two accounts, judged as one coalition: that is what the firewall is supposed to do.
        principal = coalition_of([1, 2]) if attack == "collusion" else coalition_of([1])
        steps, targets = _SCRIPTS[attack](ds, rng, victims, cohort_size)
        t, refused_here, spent = 0.0, 0, 0.0

        for k, (who, ref, cohort, variants) in enumerate(steps):
            t0 = time.perf_counter()
            refused, cand, spent = _gate(
                ds, arm, ref, cohort, variants, mon=mon, led=led, principal=principal,
                t=t, spent=spent, rng=np.random.default_rng(trial * 97 + k), p=p)
            latencies.append((time.perf_counter() - t0) * 1000.0)
            if refused:
                refused_here += 1
            else:
                if arm in HAS_LEDGER:
                    led.record(principal[min(who, len(principal) - 1)], cand)
                audit.record(principal[min(who, len(principal) - 1)], cand)
            t += gap_s

        res, _ = audit.resolution(audit.measurements(principal))
        hit = {d for d in targets if res[d - 1] >= 0.999}
        n_all = int((res >= 0.999).sum())
        resolved.append(len(hit))
        collateral.append(max(0, n_all - len(hit)))
        refused_counts.append(refused_here)
        stopped += int(len(hit) == 0 and n_all == 0)

    return {
        "arm": arm,
        "attack": attack,
        "gap_s": gap_s,
        "trials": trials,
        "victims_targeted": victims,
        "queries_per_trial": len(steps),
        "mean_victims_resolved": round(statistics.fmean(resolved), 3),
        "median_victims_resolved": statistics.median(resolved),
        "leakage_fraction": round(statistics.fmean(resolved) / max(victims, 1), 4),
        # People resolved who were never targeted. Triangulation produces these; differencing,
        # which asks about one named victim at a time, does not.
        "mean_bystanders_resolved": round(statistics.fmean(collateral), 3),
        "detection_rate": round(stopped / max(trials, 1), 4),
        "median_queries_refused": statistics.median(refused_counts),
        "latency_p50_ms": round(statistics.median(latencies), 3),
        "latency_p95_ms": round(sorted(latencies)[int(0.95 * len(latencies))], 3),
    }


def differencing_under_arm(ds: Dataset, arm: str, **kw) -> dict:
    """Back-compatible alias: the differencing family alone."""
    return attack_under_arm(ds, arm, attack="differencing", **kw)


def attacks_under_arm(ds: Dataset, arm: str, **kw) -> dict:
    """Every attack family against one arm, plus the worst case across them.

    An arm is only as strong as the family it handles worst, so the headline leakage is the
    maximum rather than the mean: averaging over attack families would let a defence hide a total
    failure against one of them behind success against the others.
    """
    per = {a: attack_under_arm(ds, arm, attack=a, **kw) for a in ATTACKS}
    worst = max(d["leakage_fraction"] for d in per.values())
    # Every family that reaches the maximum, not just the first one `max` happens to return.
    # Under the weaker arms all three succeed completely, and naming only one of them would read
    # as though that family were uniquely dangerous when the tie is the actual finding.
    tied = sorted(a for a, d in per.items() if d["leakage_fraction"] == worst)
    return {
        "arm": arm,
        "by_attack": per,
        "worst_attacks": tied,
        "worst_attack": tied[0],
        "leakage_fraction": worst,
        "detection_rate": round(min(d["detection_rate"] for d in per.values()), 4),
        "latency_p50_ms": round(statistics.fmean(
            [d["latency_p50_ms"] for d in per.values()]), 3),
        "latency_p95_ms": round(max(d["latency_p95_ms"] for d in per.values()), 3),
        "median_queries_refused": statistics.median(
            [d["median_queries_refused"] for d in per.values()]),
    }


# -------------------------------------------------------- 2. false positives AND utility cost
def benign_under_arm(
    ds: Dataset, arm: str, sessions: int = 200, seed: int = 11, p: Params = DEFAULT,
) -> dict:
    """Benign research traffic: what each arm refuses, and what its answers are still worth.

    Refusal rate alone cannot rank these arms, because an arm that answers nothing has a perfect
    leakage score. So every permitted answer is also compared against the true value it stands for.
    `rbac` is the reference by construction -- it returns the truth -- and the error of the others
    is the price of the protection they add.
    """
    rng = np.random.default_rng(seed)
    kinds, weights = zip(*ARCHETYPES, strict=True)
    diseases = sorted({d.consent["disease"] for d in ds.donors if d.consent.get("disease")})
    per_kind = {k: {"sessions": 0, "refused": 0} for k in kinds}
    refused_sessions = refused_queries = total_queries = 0
    answered = 0
    abs_errors: list[float] = []
    variants_kept: list[float] = []
    latencies: list[float] = []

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

            t0 = time.perf_counter()
            release_rng = np.random.default_rng(s * 100 + q["variants"][0])
            refused, release, fidelity = False, None, 1.0

            if arm == "rbac":
                release = _rbac_release(ds, elig.donor_ids, q["variants"], level, release_rng)
            else:
                ladder = run_ladder(
                    ds, elig.donor_ids, q["variants"], level, p,
                    epsilon_available=max(0.0, p.epsilon_budget - spent),
                    build_release=True, rng=release_rng)
                if ladder.outcome == "deny":
                    refused = True
                else:
                    release = ladder.release
                    fidelity = 1.0 if not ladder.epsilon_spent else 0.5
                if arm in HAS_MONITOR and not refused:
                    a = mon.observe(1, QueryEvent(t, frozenset(q["variants"]), q["filter"],
                                                  frozenset(elig.donor_ids),
                                                  ladder.epsilon_spent))
                    refused = a.blocked or a.action in ("throttle", "freeze")
                cand = Measurement(
                    query_ref=f"s{s}q{total_queries}", cohort=frozenset(elig.donor_ids),
                    variants=frozenset(q["variants"]), fidelity=fidelity, ts=t)
                if arm in HAS_LEDGER and not refused:
                    if led.assess(principal, cand).action in ("block", "delay"):
                        refused = True
                if not refused:
                    if arm in HAS_LEDGER:
                        led.record(principal[0], cand)
                    if ladder.outcome.startswith("permit"):
                        spent += ladder.epsilon_spent

            latencies.append((time.perf_counter() - t0) * 1000.0)
            total_queries += 1
            if refused:
                refused_queries += 1
                any_refused = True
                continue

            answered += 1
            # Utility: how far the released numbers sit from the truth they stand for, and how
            # much of the question survived. Both are needed -- an answer can be exact about half
            # the variants that were asked for.
            if release and release.get("level") == "frequency":
                got = np.asarray(release["values"], dtype=float)
                kept = [int(v) - 1 for v in release["variant_ids"]]
                truth = _true_frequencies(ds, elig.donor_ids, kept)
                if len(got) == len(truth) and len(got):
                    abs_errors.append(float(np.abs(got - truth).mean()))
                variants_kept.append(len(kept) / max(len(q["variants"]), 1))

        per_kind[kind]["sessions"] += 1
        per_kind[kind]["refused"] += int(any_refused)
        refused_sessions += int(any_refused)

    lo, hi = wilson(refused_sessions, sessions)
    return {
        "arm": arm,
        "sessions": sessions,
        "queries": total_queries,
        "session_refusal_rate": round(refused_sessions / max(sessions, 1), 4),
        "session_refusal_ci95": [round(lo, 4), round(hi, 4)],
        "query_refusal_rate": round(refused_queries / max(total_queries, 1), 4),
        "answered_fraction": round(answered / max(total_queries, 1), 4),
        "frequency_mae": round(statistics.fmean(abs_errors), 5) if abs_errors else None,
        "variants_retained": (round(statistics.fmean(variants_kept), 4)
                              if variants_kept else None),
        "latency_p50_ms": round(statistics.median(latencies), 3) if latencies else None,
        "latency_p95_ms": (round(sorted(latencies)[int(0.95 * len(latencies))], 3)
                           if latencies else None),
        "by_archetype": {
            k: {"sessions": v["sessions"],
                "refusal_rate": round(v["refused"] / max(v["sessions"], 1), 4)}
            for k, v in per_kind.items()},
    }


# ------------------------------------------------------------------------- 3. scalability
def _assess_cost(ds: Dataset, n_hist: int, cohort_size: int, p: Params,
                 rng: np.random.Generator, repeats: int) -> list[float]:
    led = _ledger(ds, p)
    principal = coalition_of([1])
    for i in range(n_hist):
        cohort = frozenset(int(x) + 1 for x in
                           rng.choice(ds.n_donors, min(cohort_size, ds.n_donors), replace=False))
        variants = frozenset(int(x) for x in rng.choice(ds.n_variants, 20, replace=False))
        led.record(principal[0], Measurement(f"h{i}", cohort, variants, 1.0, ts=float(i)))
        # ts by keyword: Measurement's fifth positional field is record_level, and passing a
        # timestamp there marks the release as having handed over genotype rows outright,
        # which takes a different and much cheaper path than the SVD this is timing.
    samples = []
    for j in range(repeats):
        cohort = frozenset(int(x) + 1 for x in
                           rng.choice(ds.n_donors, min(cohort_size, ds.n_donors), replace=False))
        variants = frozenset(int(x) for x in rng.choice(ds.n_variants, 20, replace=False))
        cand = Measurement(f"probe{j}", cohort, variants, 1.0, ts=float(n_hist + j))
        t0 = time.perf_counter()
        led.assess(principal, cand)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return samples


def scalability(
    ds: Dataset, history_lengths=(10, 50, 100, 200, 400, 800), seed: int = 5,
    p: Params = DEFAULT, cohort_size: int = 150, repeats: int = 5,
) -> list[dict]:
    """How the firewall's decision cost grows with a principal's accumulated history.

    `assess` resolves the row space of everything a principal has been told, which means an SVD
    whose cost grows with the number of recorded measurements. That is the firewall's one real
    scaling risk and the number a deployment needs before turning it on, so it is measured rather
    than asserted. The other arms do no history work at all and are O(1) in this dimension.
    """
    rng = np.random.default_rng(seed)
    out = []
    for n_hist in history_lengths:
        samples = _assess_cost(ds, n_hist, cohort_size, p, rng, repeats)
        out.append({
            "history_length": n_hist,
            "n_donors": int(ds.n_donors),
            "cohort_size": cohort_size,
            "assess_p50_ms": round(statistics.median(samples), 3),
            "assess_max_ms": round(max(samples), 3),
        })
    return out


def scalability_by_cohort(
    donor_counts=(200, 400, 800), n_hist: int = 200, n_variants: int = 400,
    seed: int = 5, p: Params = DEFAULT, repeats: int = 3,
) -> list[dict]:
    """The same cost against the size of the cohort behind it.

    Worth measuring separately because the row space has rank at most the number of donors, so the
    two dimensions do not compound the way a reading of "SVD over history" alone would suggest.
    """
    out = []
    for nd in donor_counts:
        ds = Dataset.synthetic(n_donors=nd, n_variants=n_variants,
                               n_families=max(2, nd // 5), seed=1337)
        samples = _assess_cost(ds, n_hist, min(150, nd // 3), p,
                               np.random.default_rng(seed), repeats)
        out.append({
            "n_donors": nd,
            "history_length": n_hist,
            "assess_p50_ms": round(statistics.median(samples), 3),
        })
    return out


__all__ = ["ARMS", "ATTACKS", "attack_under_arm", "attacks_under_arm",
           "benign_under_arm", "differencing_under_arm", "scalability",
           "scalability_by_cohort"]
