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
def differencing_under_arm(
    ds: Dataset, arm: str, gap_s: float = 1200.0, trials: int = 40, seed: int = 31,
    p: Params = DEFAULT, victims: int = 8, cohort_size: int = 200,
) -> dict:
    """The differencing attack, run against each arm.

    For every victim the attacker asks for a cohort and then the same cohort minus that victim, on
    the same variants. Both answers are ordinary aggregates over ~200 people, so no per-query rule
    has anything to object to; subtracting them yields the victim exactly.

    An independent audit ledger records every answer the attacker actually received, whatever the
    arm did, so leakage is measured from what was disclosed rather than from what the arm believed
    it was doing.
    """
    rng = np.random.default_rng(seed)
    resolved, refused_counts, stopped = [], [], 0
    latencies: list[float] = []

    for trial in range(trials):
        mon = AnomalyMonitor(AnomalyConfig.from_params(p))
        led = _ledger(ds, p)
        audit = _ledger(ds, p)  # ground truth: what the attacker was told
        principal = coalition_of([1])
        t, refused_here, spent = 0.0, 0, 0.0
        pool = [int(x) + 1 for x in rng.choice(ds.n_donors, cohort_size + victims, replace=False)]

        for i in range(victims):
            victim = pool[i]
            base = frozenset(pool[victims:] + [victim])
            variants = frozenset(int(x) for x in rng.choice(ds.n_variants, 20, replace=False))
            for ref, cohort in ((f"v{i}-with", base), (f"v{i}-without", base - {victim})):
                t0 = time.perf_counter()
                refused = False
                fidelity = 1.0

                if arm in HAS_PER_QUERY:
                    ladder = run_ladder(
                        ds, sorted(cohort), sorted(variants), "frequency", p,
                        epsilon_available=max(0.0, p.epsilon_budget - spent),
                        build_release=False, rng=np.random.default_rng(trial * 97 + i))
                    if ladder.outcome == "deny":
                        refused = True
                    else:
                        spent += ladder.epsilon_spent
                        fidelity = 1.0 if not ladder.epsilon_spent else 0.5
                if arm in HAS_MONITOR and not refused:
                    a = mon.observe(1, QueryEvent(t, variants, {}, cohort))
                    refused = a.blocked or a.action in ("throttle", "freeze")

                cand = Measurement(query_ref=ref, cohort=cohort, variants=variants,
                                   fidelity=fidelity, ts=t)
                if arm in HAS_LEDGER and not refused:
                    if led.assess(principal, cand).action in ("block", "delay"):
                        refused = True

                latencies.append((time.perf_counter() - t0) * 1000.0)
                if refused:
                    refused_here += 1
                else:
                    if arm in HAS_LEDGER:
                        led.record(principal[0], cand)
                    audit.record(principal[0], cand)
                t += gap_s

        res, _ = audit.resolution(audit.measurements(principal))
        n_resolved = int((res >= 0.999).sum())
        resolved.append(n_resolved)
        refused_counts.append(refused_here)
        stopped += int(n_resolved == 0)

    return {
        "arm": arm,
        "attack": "differencing",
        "gap_s": gap_s,
        "trials": trials,
        "victims_targeted": victims,
        "mean_victims_resolved": round(statistics.fmean(resolved), 3),
        "median_victims_resolved": statistics.median(resolved),
        "leakage_fraction": round(statistics.fmean(resolved) / max(victims, 1), 4),
        "detection_rate": round(stopped / max(trials, 1), 4),
        "median_queries_refused": statistics.median(refused_counts),
        "latency_p50_ms": round(statistics.median(latencies), 3),
        "latency_p95_ms": round(sorted(latencies)[int(0.95 * len(latencies))], 3),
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


__all__ = ["ARMS", "benign_under_arm", "differencing_under_arm", "scalability",
           "scalability_by_cohort"]
