"""`make eval-twin`: what a synthetic genetic twin costs and what it still leaks.

Writes docs/twin-eval.json and docs/twin-eval.md. The markdown is GENERATED and must never be
hand-edited, so every number in it can be reproduced by re-running this command.

    python -m redteam.run_twin_eval            # full run
    python -m redteam.run_twin_eval --quick    # CI smoke test, writes nothing unless --write

Three experiments:

  trade_off   One cohort, every generator setting, so the privacy/utility curve can be read off a
              single table rather than argued about.
  scaling     How membership risk moves with the number of donors and the number of variants. This
              is the part a steward can act on: the attacker's advantage is governed by how many
              markers are released per person in the cohort.
  control     A generator rigged to copy whole real people. It exists to fail. If the risk metrics
              do not catch it the command exits non-zero, because metrics that cannot detect a
              known breach are not evidence of anything when they come back clean.

Synthetic cohort throughout. The limitations in docs/eval-results.md apply unchanged: these are
measurements against the attackers implemented here, on generated data, and are not evidence about
any real database or any real participant.
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.core.twin import TwinConfig, build
from app.data.synth import generate

DOCS = Path(__file__).resolve().parents[2] / "docs"
MAIN_SEED = 1337

# The configurations the trade-off table reports. Epsilon spans from "private and useless" to
# "effectively unbounded", because the point of the table is to show where the turn happens.
EPSILONS = (1.0, 10.0, 100.0, 1000.0, 10000.0, None)
BLOCK_FRACTIONS = (0.01, 0.05, 0.25, 0.5, 1.0)  # of the variant count; 1.0 is the control


def _cohort(n_donors: int, n_variants: int, seed: int = MAIN_SEED):
    c = generate(n_donors=n_donors, n_variants=n_variants,
                 n_families=max(2, n_donors // 5), seed=seed)
    return c.genotypes, [d["population"] for d in c.donors]


def _row(report, label: str) -> dict:
    u, x, m = report.utility, report.reidentification, report.membership
    return {
        "label": label,
        "mode": report.config.mode,
        "epsilon": report.config.epsilon,
        "block_size": report.config.block_size if report.config.mode == "blocks" else None,
        "n_training": report.source["n_training"],
        "n_variants": report.source["n_variants"],
        "allele_frequency_corr": u["allele_frequency_corr"],
        "ld_retained": u["ld_retained"],
        "task_utility_retained": u["task_utility_retained"],
        "exact_copies": x["exact_copies"],
        "distance_ratio": x["distance_ratio"],
        "memorisation": x["memorisation"],
        "membership_auc": m["auc"],
        "membership_auc_ci95": m["auc_ci95_halfwidth"],
    }


def trade_off(n_donors: int, n_variants: int, trials: int) -> list[dict]:
    g, pops = _cohort(n_donors, n_variants)
    out = []
    for eps in EPSILONS:
        cfg = TwinConfig(mode="marginal", epsilon=eps, seed=MAIN_SEED)
        out.append(_row(build(g, pops, cfg, membership_trials=trials),
                        f"marginal eps={eps if eps is not None else 'none'}"))
    for frac in BLOCK_FRACTIONS:
        size = max(1, int(round(n_variants * frac)))
        cfg = TwinConfig(mode="blocks", block_size=size, seed=MAIN_SEED)
        out.append(_row(build(g, pops, cfg, membership_trials=trials),
                        f"blocks size={size} ({frac:g}x variants)"))
    return out


def scaling(trials: int, donor_counts, variant_counts) -> dict:
    """Membership risk against cohort shape, with the generator held fixed at its most useful and
    least private setting: marginal frequencies taken without noise. Anything more private leaks
    less, so these are upper bounds for the marginal family."""
    by_donors, by_variants = [], []
    for n in donor_counts:
        g, pops = _cohort(n, 200)
        r = build(g, pops, TwinConfig(mode="marginal", epsilon=None, seed=MAIN_SEED),
                  membership_trials=trials)
        by_donors.append({"n_donors": n, "n_variants": 200,
                          "variants_per_donor": round(200 / n, 4),
                          "membership_auc": r.membership["auc"],
                          "task_utility_retained": r.utility["task_utility_retained"]})
    for v in variant_counts:
        g, pops = _cohort(600, v)
        r = build(g, pops, TwinConfig(mode="marginal", epsilon=None, seed=MAIN_SEED),
                  membership_trials=trials)
        by_variants.append({"n_donors": 600, "n_variants": v,
                            "variants_per_donor": round(v / 600, 4),
                            "membership_auc": r.membership["auc"],
                            "task_utility_retained": r.utility["task_utility_retained"]})
    return {"by_donors": by_donors, "by_variants": by_variants}


def control(n_donors: int, n_variants: int, trials: int) -> dict:
    """The rigged generator. Every record is a verbatim copy of a real participant."""
    g, pops = _cohort(n_donors, n_variants)
    r = build(g, pops, TwinConfig(mode="blocks", block_size=n_variants, seed=MAIN_SEED),
              membership_trials=trials)
    x = r.reidentification
    return {
        "exact_copies": x["exact_copies"],
        "exact_copy_rate": x["exact_copy_rate"],
        "distance_ratio": x["distance_ratio"],
        "memorisation": x["memorisation"],
        "caught": bool(x["exact_copies"] > 0 and x["memorisation"] == "copied"),
        "limits_warn": any("Do not release this twin" in line for line in r.limits),
    }


def to_markdown(r: dict) -> str:
    m = r["meta"]
    out = [
        "# Synthetic genetic twin: utility and residual risk",
        "",
        "GENERATED by `make eval-twin` — do not hand-edit. "
        f"Seed {m['seed']}, {m['membership_trials']} membership trials per point, "
        f"generated {m['generated_at']}.",
        "",
        "Synthetic cohort. Every figure here is a measurement against the two attackers in "
        "`app/core/twin.py` — nearest-record matching and a likelihood-ratio membership test — "
        "and says nothing about attackers not implemented there. A twin is never anonymous data.",
        "",
        "## The trade-off",
        "",
        f"One cohort of {m['trade_off_donors']} donors and {m['trade_off_variants']} variants. "
        "`utility` is the fraction of a population-classification task retained against what the "
        "real cohort itself reaches; `LD` is linkage retained against a resample of the real "
        "cohort, which is the ceiling any sample this size can reach. `ratio` below 1 means the "
        "twin sits closer to the donors it was built from than to donors it never saw.",
        "",
        "| generator | freq r | LD | utility | copies | ratio | memorisation | membership AUC |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in r["trade_off"]:
        out.append(
            f"| {row['label']} | {row['allele_frequency_corr']} | {row['ld_retained']} | "
            f"{row['task_utility_retained']} | {row['exact_copies']} | {row['distance_ratio']} | "
            f"{row['memorisation']} | {row['membership_auc']} ± {row['membership_auc_ci95']} |"
        )
    out += [
        "",
        "## How risk scales with the cohort",
        "",
        "Generator held at marginal frequencies with no noise: the most useful and least private "
        "setting of that family, so these are its upper bounds.",
        "",
        "| donors | variants | variants per donor | membership AUC | utility |",
        "|---|---|---|---|---|",
    ]
    for row in r["scaling"]["by_donors"] + r["scaling"]["by_variants"]:
        out.append(f"| {row['n_donors']} | {row['n_variants']} | {row['variants_per_donor']} | "
                   f"{row['membership_auc']} | {row['task_utility_retained']} |")
    c = r["control"]
    out += [
        "",
        "## Positive control",
        "",
        "A generator rigged to copy whole real people, so the metrics have a known breach to find. "
        f"Caught: **{c['caught']}** — {c['exact_copies']} exact copies "
        f"({c['exact_copy_rate'] * 100:.0f}% of records), distance ratio {c['distance_ratio']}, "
        f"graded `{c['memorisation']}`, release warning present: {c['limits_warn']}. "
        "`make eval-twin` exits non-zero if this stops being caught, because a clean report from "
        "metrics that cannot see this one would mean nothing.",
        "",
        "## What this does not show",
        "",
        "- One synthetic cohort, one family structure, one generator family. A real cohort has "
        "population structure, relatedness and genotyping artefacts this one does not.",
        "- Two attackers. A membership AUC near 0.5 means these two found nothing, not that a "
        "third would.",
        "- The differential privacy figures cover the allele-frequency release only, under "
        "add/remove-one-donor adjacency, and assume population labels and per-population cohort "
        "sizes are already public. Block resampling has no guarantee at any setting.",
        "- No measurement here licenses releasing a twin. It prices the decision; a steward still "
        "makes it.",
        "",
    ]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quick", action="store_true", help="small run for CI")
    ap.add_argument("--write", action="store_true", help="write docs even with --quick")
    args = ap.parse_args()

    trials = 5 if args.quick else 25
    donors = 160 if args.quick else 600
    variants = 200 if args.quick else 600
    donor_counts = (150, 300) if args.quick else (150, 300, 600, 1200, 2400)
    variant_counts = (50, 200) if args.quick else (50, 100, 200, 400, 800)

    results = {
        "meta": {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "seed": MAIN_SEED,
            "membership_trials": trials,
            "trade_off_donors": donors,
            "trade_off_variants": variants,
            "python": platform.python_version(),
            "quick": args.quick,
        },
        "trade_off": trade_off(donors, variants, trials),
        "scaling": scaling(trials, donor_counts, variant_counts),
        "control": control(donors, variants, trials),
    }

    if args.write or not args.quick:
        (DOCS / "twin-eval.json").write_text(json.dumps(results, indent=2) + "\n",
                                             encoding="utf-8")
        (DOCS / "twin-eval.md").write_text(to_markdown(results), encoding="utf-8")
        print(f"wrote {DOCS / 'twin-eval.json'} and {DOCS / 'twin-eval.md'}")

    for row in results["trade_off"]:
        print(f"{row['label']:>34}: utility={str(row['task_utility_retained']):>7} "
              f"copies={row['exact_copies']:>4} memo={row['memorisation']:>7} "
              f"auc={row['membership_auc']}")

    c = results["control"]
    if not c["caught"]:
        print("REGRESSION: a twin made of verbatim copies of real people was not detected "
              f"({c['exact_copies']} copies found, graded {c['memorisation']!r}). The risk "
              "metrics are not working, so no clean result from them means anything.",
              file=sys.stderr)
        return 1
    if not c["limits_warn"]:
        print("REGRESSION: the control was detected but the report did not warn against "
              "releasing it.", file=sys.stderr)
        return 1
    print(f"positive control caught: {c['exact_copies']} exact copies, graded {c['memorisation']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
