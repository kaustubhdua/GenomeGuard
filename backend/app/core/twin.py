"""Synthetic genetic twin: a stand-in cohort for the record-level access this system never grants.

Why this exists
---------------
`transform.run_ladder` downgrades every record-level request to counts, unconditionally: genotype
rows are never released. That is the right default, but it leaves a real researcher with nothing
when they genuinely need record-level *structure* rather than any particular person's genome --
developing a pipeline, sizing a study, testing a method, debugging a model. The twin is the
substitute. It is the only route in GenomeGuard by which anything shaped like a genotype matrix
leaves the system.

A substitute is only honest if its cost and its residual risk are both measured, so generating a
twin and evaluating it are one operation here (`build`), not two. The report that comes back
carries the utility retained, the risk still present, and the assumptions both rest on.

What is preserved, and the knob that decides
--------------------------------------------
Two generators, chosen by `TwinConfig.mode`, spanning the privacy/utility trade-off rather than
pretending it away:

  "marginal"  Each synthetic genotype is an independent Hardy-Weinberg draw from the per-population
              allele frequencies. Preserves allele frequencies and population structure; destroys
              linkage disequilibrium entirely. With `epsilon` set, the only quantity taken from the
              real cohort is a Laplace-noised frequency vector, so the twin is post-processing of a
              differentially private release -- see `dp_statement()` for exactly what that does and
              does not cover.

  "blocks"    Each synthetic record is assembled from contiguous blocks of variants, each block
              copied from a randomly chosen real donor of the same population. Preserves local LD.
              `block_size` is the knob: 1 behaves like per-variant resampling, and a block size at
              or above the variant count makes every synthetic record a verbatim copy of a real
              one. It is NOT differentially private at any block size, and the risk metrics below
              are the only thing standing between it and a re-identification. The evaluation is
              built to make that visible rather than to reassure.

Honesty
-------
Nothing here certifies anonymity, and no field of the report says a twin is anonymous or safe.
`TwinReport.limits` is never empty: it always states that the risk figures are measurements against
the specific attackers implemented here, at one dataset and one configuration, and that an attacker
with other side information is not covered. A measured AUC of 0.5 means these attacks found nothing,
not that nothing is there. `backend/tests/test_twin.py` holds that line as a test.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

MODES = ("marginal", "blocks")

# L1 sensitivity, per variant, of a per-population allele COUNT vector under add/remove-one-donor
# adjacency: a donor carries 0, 1 or 2 alt alleles, so removing them moves that variant's count by
# at most 2. Across V variants the vector's L1 sensitivity is 2V, which is why the noise a twin
# needs grows with the number of variants released and why epsilon has to grow with it to match.
FREQ_SENSITIVITY = 2.0

# Frequencies are clipped away from 0 and 1 so Hardy-Weinberg log-probabilities stay finite. The
# same clip as Dataset.alt_freq, for comparability.
CLIP = 1e-4


# --------------------------------------------------------------------------------- configuration
@dataclass(frozen=True)
class TwinConfig:
    """How to build a twin. `n_records` defaults to the size of the source cohort."""

    mode: str = "marginal"
    block_size: int = 64
    epsilon: float | None = None  # marginal mode only; None = frequencies used as they are
    n_records: int | None = None
    seed: int = 1337

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}, got {self.mode!r}")
        if self.block_size < 1:
            raise ValueError("block_size must be at least 1")
        if self.epsilon is not None:
            if self.epsilon <= 0:
                raise ValueError("epsilon must be positive when set")
            if self.mode != "marginal":
                raise ValueError(
                    "epsilon applies to the marginal generator only: block resampling copies real "
                    "genotypes and no choice of epsilon makes it differentially private"
                )
        if self.n_records is not None and self.n_records < 1:
            raise ValueError("n_records must be at least 1")

    def to_json(self) -> dict:
        return {"mode": self.mode, "block_size": self.block_size, "epsilon": self.epsilon,
                "n_records": self.n_records, "seed": self.seed}


# ------------------------------------------------------------------------------------ generation
def _population_index(populations: list[str]) -> tuple[list[str], np.ndarray]:
    """Stable population labels and a per-donor index into them."""
    labels = sorted(set(populations))
    pos = {p: i for i, p in enumerate(labels)}
    return labels, np.array([pos[p] for p in populations], dtype=int)


def _frequencies(
    genotypes: np.ndarray, pop_idx: np.ndarray, n_pops: int,
    epsilon: float | None, rng: np.random.Generator,
) -> np.ndarray:
    """Per-population alt-allele frequency, (n_pops, V). With epsilon, each population's vector is
    released under Laplace noise with its own share of the budget, then clipped back into [0, 1]."""
    n_variants = genotypes.shape[1]
    freq = np.zeros((n_pops, n_variants), dtype=float)
    for k in range(n_pops):
        rows = genotypes[pop_idx == k]
        if len(rows) == 0:
            continue
        counts = rows.sum(axis=0).astype(float)
        if epsilon is not None:
            # The budget is split evenly across populations: each donor sits in exactly one, so
            # this is parallel composition and the split is conservative rather than required.
            scale = FREQ_SENSITIVITY * n_variants / (epsilon / n_pops)
            counts = counts + rng.laplace(0.0, scale, size=counts.shape)
        freq[k] = np.clip(counts / (2.0 * max(len(rows), 1)), CLIP, 1 - CLIP)
    return freq


def _marginal(freq: np.ndarray, synth_pop: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Independent Hardy-Weinberg draws: g ~ Binomial(2, p) at every variant."""
    out = np.zeros((len(synth_pop), freq.shape[1]), dtype=np.int8)
    for k in np.unique(synth_pop):
        rows = synth_pop == k
        out[rows] = rng.binomial(2, freq[k], size=(int(rows.sum()), freq.shape[1]))
    return out


def _blocks(
    genotypes: np.ndarray, pop_idx: np.ndarray, synth_pop: np.ndarray,
    block_size: int, rng: np.random.Generator,
) -> np.ndarray:
    """Contiguous-block resampling within population: each block of each synthetic record is copied
    from one real donor of the same population, so LD inside a block survives and LD across block
    boundaries does not."""
    n_variants = genotypes.shape[1]
    out = np.zeros((len(synth_pop), n_variants), dtype=np.int8)
    bounds = list(range(0, n_variants, block_size))
    by_pop = {k: np.where(pop_idx == k)[0] for k in np.unique(pop_idx)}
    for i, k in enumerate(synth_pop):
        donors = by_pop.get(int(k))
        if donors is None or len(donors) == 0:
            continue
        for start in bounds:
            stop = min(start + block_size, n_variants)
            out[i, start:stop] = genotypes[int(rng.choice(donors)), start:stop]
    return out


# ------------------------------------------------------------------------------------- utility
def _ld_r2(g: np.ndarray, pairs: np.ndarray) -> np.ndarray:
    """r^2 between the given variant pairs, as a plain genotype correlation."""
    a, b = g[:, pairs[:, 0]].astype(float), g[:, pairs[:, 1]].astype(float)
    a = a - a.mean(axis=0)
    b = b - b.mean(axis=0)
    denom = np.sqrt((a * a).sum(axis=0) * (b * b).sum(axis=0))
    with np.errstate(invalid="ignore", divide="ignore"):
        r = np.where(denom > 0, (a * b).sum(axis=0) / denom, 0.0)
    return r**2


def _hwe_log_likelihood(g: np.ndarray, freq: np.ndarray) -> np.ndarray:
    """log P(genotype | population) under Hardy-Weinberg, up to a constant that does not depend on
    the population, so it is usable for argmax classification. Returns (n_rows, n_pops)."""
    x = g.astype(float)
    lp, lq = np.log(freq), np.log(1.0 - freq)  # (n_pops, V)
    return x @ lp.T + (2.0 - x) @ lq.T


def _classify_populations(train: np.ndarray, train_pop: np.ndarray,
                          test: np.ndarray, test_pop: np.ndarray, n_pops: int) -> float:
    """Train-on-synthetic, test-on-real accuracy for a Hardy-Weinberg population classifier: the
    standard TSTR protocol. Chance is 1/n_pops, or the majority-class rate if populations are
    unbalanced, so the caller reports the baseline alongside."""
    freq = np.zeros((n_pops, train.shape[1]))
    for k in range(n_pops):
        rows = train[train_pop == k]
        freq[k] = (np.clip(rows.sum(axis=0) / (2.0 * len(rows)), CLIP, 1 - CLIP)
                   if len(rows) else 0.5)
    pred = _hwe_log_likelihood(test, freq).argmax(axis=1)
    return float((pred == test_pop).mean())


def utility(
    real: np.ndarray, real_pop: np.ndarray, synth: np.ndarray, synth_pop: np.ndarray,
    n_pops: int, rng: np.random.Generator, n_pairs: int = 2000, pair_seed: int = 5150,
) -> dict:
    """What survived. Three measures, each a thing a researcher would actually do with the data:
    allele frequencies, linkage disequilibrium, and a downstream classification task."""
    n_variants = real.shape[1]
    f_real = real.sum(axis=0) / (2.0 * len(real))
    f_synth = synth.sum(axis=0) / (2.0 * len(synth))
    freq_corr = (float(np.corrcoef(f_real, f_synth)[0, 1])
                 if f_real.std() > 0 and f_synth.std() > 0 else 0.0)

    # LD is measured on a fixed random sample of variant pairs, the same pairs in both datasets.
    ld_corr, ld_mae, ld_ceiling = None, None, None
    if n_variants >= 2:
        # Drawn from their own fixed seed, not the caller's generator: every configuration in a
        # sweep must be scored on the same variant pairs or the LD column compares nothing.
        pair_rng = np.random.default_rng(pair_seed)
        k = min(n_pairs, n_variants * (n_variants - 1) // 2)
        pairs = np.column_stack([pair_rng.integers(0, n_variants, k),
                                 pair_rng.integers(0, n_variants, k)])
        pairs = pairs[pairs[:, 0] != pairs[:, 1]]
        if len(pairs):
            r2_real, r2_synth = _ld_r2(real, pairs), _ld_r2(synth, pairs)
            ld_mae = float(np.abs(r2_real - r2_synth).mean())
            ld_corr = (float(np.corrcoef(r2_real, r2_synth)[0, 1])
                       if r2_real.std() > 0 and r2_synth.std() > 0 else 0.0)
            # r^2 estimated from a few hundred people is noisy, so even a perfect generator scores
            # well below 1 here. The ceiling is what a bootstrap resample of the real cohort -- the
            # best any sample of this size can do -- reaches on the same pairs.
            boot = real[pair_rng.integers(0, len(real), len(synth))]
            r2_boot = _ld_r2(boot, pairs)
            ld_ceiling = (float(np.corrcoef(r2_real, r2_boot)[0, 1])
                          if r2_real.std() > 0 and r2_boot.std() > 0 else 0.0)

    # TSTR: fit the classifier on the twin, score it on the real cohort. The real-on-real number is
    # the ceiling this task can reach at all, so the ratio is the honest "fraction retained".
    tstr = _classify_populations(synth, synth_pop, real, real_pop, n_pops)
    trtr = _classify_populations(real, real_pop, real, real_pop, n_pops)
    counts = np.bincount(real_pop, minlength=n_pops)
    majority = float(counts.max() / counts.sum()) if counts.sum() else 0.0

    return {
        "allele_frequency_corr": round(freq_corr, 4),
        "allele_frequency_mae": round(float(np.abs(f_real - f_synth).mean()), 5),
        "ld_r2_corr": None if ld_corr is None else round(ld_corr, 4),
        "ld_r2_mae": None if ld_mae is None else round(ld_mae, 5),
        "ld_r2_corr_ceiling": None if ld_ceiling is None else round(ld_ceiling, 4),
        "ld_retained": (
            None if not ld_ceiling or ld_ceiling <= 0
            else round(max(0.0, ld_corr) / ld_ceiling, 4)
        ),
        "population_accuracy_tstr": round(tstr, 4),
        "population_accuracy_real": round(trtr, 4),
        "population_accuracy_baseline": round(majority, 4),
        "task_utility_retained": (
            round(max(0.0, (tstr - majority)) / max(1e-9, (trtr - majority)), 4)
            if trtr > majority else None
        ),
    }


# ---------------------------------------------------------------------------------------- risk
def _min_hamming(synth: np.ndarray, real: np.ndarray, chunk: int = 64) -> np.ndarray:
    """Distance from each synthetic record to its closest real record, counting variants that
    differ. Chunked so the pairwise matrix never has to exist all at once."""
    out = np.empty(len(synth), dtype=int)
    for i in range(0, len(synth), chunk):
        block = synth[i:i + chunk].astype(np.int16)
        # (chunk, 1, V) vs (1, N, V) -> (chunk, N)
        diff = (block[:, None, :] != real.astype(np.int16)[None, :, :]).sum(axis=2)
        out[i:i + chunk] = diff.min(axis=1)
    return out


def reidentification_risk(
    synth: np.ndarray, train: np.ndarray, holdout: np.ndarray,
    repeats: int = 5, seed: int = 97,
) -> dict:
    """Has the generator memorised individuals?

    The test is comparative, because raw closeness means nothing on its own: genomes of the same
    population resemble each other, so a synthetic record is bound to sit near *some* real one. What
    matters is whether it sits closer to the donors it was built from than to donors it never saw.
    `distance_ratio` below 1 means it does, and the margin is the memorisation. A ratio at or above
    1 means these records are no closer to the training cohort than an unrelated real person is.

    The two sets are compared at equal size. A minimum taken over more candidates is smaller for
    that reason alone, and the training cohort is normally the larger of the two, so comparing them
    as they come reports memorisation for every generator including ones that cannot memorise. The
    larger set is subsampled to the smaller one's size, `repeats` times, and the medians averaged.
    """
    if len(holdout) == 0:
        raise ValueError("re-identification needs a holdout of real donors the twin never saw")
    rng = np.random.default_rng(seed)
    n = min(len(train), len(holdout))
    med_train, med_holdout = [], []
    for _ in range(repeats):
        t = train[rng.choice(len(train), n, replace=False)]
        h = holdout[rng.choice(len(holdout), n, replace=False)]
        med_train.append(float(np.median(_min_hamming(synth, t))))
        med_holdout.append(float(np.median(_min_hamming(synth, h))))
    mt, mh = float(np.mean(med_train)), float(np.mean(med_holdout))
    ratio = (mt / mh) if mh > 0 else None
    # Exact copies are checked against the whole training cohort, not a subsample: one verbatim
    # copy anywhere is disqualifying and must not depend on which donors were drawn.
    exact = int((_min_hamming(synth, train) == 0).sum())
    return {
        "exact_copies": exact,
        "exact_copy_rate": round(exact / len(synth), 4),
        "median_distance_to_training": round(mt, 2),
        "median_distance_to_holdout": round(mh, 2),
        "compared_at_n": int(n),
        "distance_ratio": None if ratio is None else round(ratio, 4),
        "memorisation": _grade_memorisation(exact, ratio),
        "n_variants": int(synth.shape[1]),
    }


# Reporting thresholds for the distance ratio. These are a convention for turning a continuous
# measurement into something a steward can act on, not a result: there is no value of the ratio at
# which a twin becomes safe to release. Any exact copy is "copied" whatever the ratio says.
STRONG_MEMORISATION_RATIO = 0.90
WEAK_MEMORISATION_RATIO = 0.98


def _grade_memorisation(exact: int, ratio: float | None) -> str:
    """"copied" | "strong" | "weak" | "none" -- how much closer the twin sits to the donors it was
    built from than to donors it never saw. A marginal generator cannot copy anyone and still
    scores slightly under 1, because its frequencies came from the training cohort; that is the
    membership signal showing up as distance, and "weak" is the honest name for it."""
    if exact > 0:
        return "copied"
    if ratio is None:
        return "none"
    if ratio < STRONG_MEMORISATION_RATIO:
        return "strong"
    if ratio < WEAK_MEMORISATION_RATIO:
        return "weak"
    return "none"


def _auc(pos: np.ndarray, neg: np.ndarray) -> float:
    """Mann-Whitney AUC, ties counted as half, as in redteam.attacks."""
    if len(pos) == 0 or len(neg) == 0:
        return 0.5
    order = np.argsort(np.concatenate([pos, neg]), kind="mergesort")
    ranks = np.empty(len(order), dtype=float)
    ranks[order] = np.arange(1, len(order) + 1)
    # average ranks within ties
    allv = np.concatenate([pos, neg])
    for v in np.unique(allv):
        m = allv == v
        if m.sum() > 1:
            ranks[m] = ranks[m].mean()
    r_pos = ranks[: len(pos)].sum()
    return float((r_pos - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)))


def membership_risk(
    synth: np.ndarray, members: np.ndarray, nonmembers: np.ndarray, reference: np.ndarray,
    trials: int = 20, seed: int = 11, n_test: int = 40,
) -> dict:
    """Can an attacker tell who the twin was built from?

    The same Sankararaman-style likelihood ratio that `redteam.attacks.membership_inference` runs
    against an aggregate release, pointed at frequencies estimated from the twin instead. The
    attacker holds a target's genotype and a public reference panel and asks whether the target was
    in the cohort behind this release. AUC 0.5 is no signal; 1.0 is certainty.
    """
    rng = np.random.default_rng(seed)
    f = np.clip(synth.sum(axis=0) / (2.0 * len(synth)), 0.005, 0.995)
    p = np.clip(reference.mean(axis=0) / 2.0, 0.005, 0.995)
    w1, w0 = np.log(f / p), np.log((1 - f) / (1 - p))

    def score(rows: np.ndarray) -> np.ndarray:
        x = rows.astype(float) / 2.0
        return x @ w1 + (1 - x) @ w0

    aucs = []
    for _ in range(trials):
        m = members[rng.choice(len(members), min(n_test, len(members)), replace=False)]
        n = nonmembers[rng.choice(len(nonmembers), min(n_test, len(nonmembers)), replace=False)]
        aucs.append(_auc(score(m), score(n)))
    mean = float(np.mean(aucs))
    # Half-width of a normal 95% interval over the trials; with one trial there is no spread to
    # report, which is a property of the experiment and not a zero-uncertainty result.
    ci = (1.96 * float(np.std(aucs, ddof=1)) / math.sqrt(len(aucs))) if len(aucs) > 1 else None
    return {
        "auc": round(mean, 4),
        "auc_ci95_halfwidth": None if ci is None else round(ci, 4),
        "trials": trials,
        "n_members_scored": int(min(n_test, len(members))),
        "n_nonmembers_scored": int(min(n_test, len(nonmembers))),
        "advantage_over_chance": round(abs(mean - 0.5) * 2, 4),
    }


# -------------------------------------------------------------------------------------- report
@dataclass
class TwinReport:
    """A twin and everything measured about it. `limits` is never empty by construction."""

    config: TwinConfig
    genotypes: np.ndarray
    populations: list[str]
    utility: dict
    reidentification: dict
    membership: dict
    source: dict
    limits: list[str] = field(default_factory=list)

    def dp_statement(self) -> str:
        """What the epsilon does and does not buy, in one sentence, with no room to round up."""
        if self.config.mode != "marginal" or self.config.epsilon is None:
            return (
                "Not differentially private. This twin copies or resamples real genotypes, and no "
                "formal privacy guarantee applies to it at any setting; the risk figures below are "
                "measurements, not bounds."
            )
        return (
            f"The only quantity taken from the real cohort is a per-population allele-frequency "
            f"vector released under Laplace noise at epsilon={self.config.epsilon:g}, split evenly "
            f"across {len(set(self.populations))} populations. Everything else is post-processing "
            f"of that release, so the twin inherits its guarantee. The guarantee covers the "
            f"frequency vector under add/remove-one-donor adjacency and assumes each donor's "
            f"population label and the per-population cohort sizes are already public: those are "
            f"used to build the twin and are not themselves protected by this epsilon."
        )

    def to_json(self, include_records: bool = False) -> dict:
        out = {
            "config": self.config.to_json(),
            "source": self.source,
            "n_records": int(len(self.genotypes)),
            "utility": self.utility,
            "reidentification": self.reidentification,
            "membership": self.membership,
            "differential_privacy": self.dp_statement(),
            "limits": self.limits,
        }
        if include_records:
            out["records"] = self.genotypes.tolist()
            out["record_populations"] = self.populations
        return out


def _limits(config: TwinConfig, reid: dict, mem: dict) -> list[str]:
    """Always returns at least the two statements that must never be dropped: what the numbers do
    not cover, and the refusal to call the result anonymous."""
    out = [
        "These are measurements against the two attackers implemented here -- nearest-record "
        "matching and a likelihood-ratio membership test with a reference panel -- on one dataset "
        "at one configuration. An attacker with other side information, other statistics, or a "
        "stronger model is not covered, and a low score here is evidence that these attacks "
        "failed, not that none exists.",
        "This twin is not anonymous data and must not be handled as though it were. It is derived "
        "from real participants and carries residual, measured risk; releasing it is a decision "
        "about how much of that risk is acceptable, not a way of avoiding the decision.",
    ]
    if config.mode == "blocks":
        out.append(
            f"Block resampling copies real genotypes in runs of {config.block_size} variants. Risk "
            f"rises with block size and the generator offers no formal bound; at a block size "
            f"reaching the variant count every record is a verbatim copy of a real participant."
        )
    if config.epsilon is None and config.mode == "marginal":
        out.append(
            "Allele frequencies were taken from the real cohort without noise, so this twin has no "
            "formal guarantee either. Set epsilon to get one."
        )
    if reid.get("exact_copies", 0) > 0:
        out.append(
            f"{reid['exact_copies']} synthetic record(s) are byte-for-byte identical to a real "
            f"participant's genotype. Do not release this twin."
        )
    elif reid.get("memorisation") == "strong":
        out.append(
            f"Synthetic records sit markedly closer to the donors this twin was built from "
            f"(distance ratio {reid.get('distance_ratio')}) than to donors it never saw. That is "
            f"memorisation of individuals even without exact copies."
        )
    if mem.get("auc", 0.5) >= 0.6:
        out.append(
            f"Membership inference reached AUC {mem['auc']}, so the twin discloses who was in the "
            f"source cohort well above chance."
        )
    return out


def build(
    genotypes: np.ndarray,
    populations: list[str],
    config: TwinConfig | None = None,
    holdout_fraction: float = 0.25,
    membership_trials: int = 20,
) -> TwinReport:
    """Generate a twin and evaluate it, in one step, because a twin without its numbers is not a
    deliverable.

    The source cohort is split: the twin is built from the training part only, and the holdout is
    kept back so re-identification has an honest comparison and membership inference has genuine
    non-members. Both are necessary -- without a holdout neither metric means anything -- so the
    split is not optional and is reported in `source`.
    """
    config = config or TwinConfig()
    if genotypes.ndim != 2 or genotypes.shape[0] == 0 or genotypes.shape[1] == 0:
        raise ValueError("genotypes must be a non-empty (n_donors, n_variants) matrix")
    if len(populations) != genotypes.shape[0]:
        raise ValueError(
            f"populations has {len(populations)} labels for {genotypes.shape[0]} donors"
        )
    if not 0.0 < holdout_fraction < 1.0:
        raise ValueError("holdout_fraction must be strictly between 0 and 1")

    rng = np.random.default_rng(config.seed)
    labels, pop_idx = _population_index(populations)
    n_donors = genotypes.shape[0]

    n_holdout = max(1, int(round(n_donors * holdout_fraction)))
    if n_donors - n_holdout < 2:
        raise ValueError(
            f"{n_donors} donors is too few to split into a training cohort and a holdout at "
            f"holdout_fraction={holdout_fraction}"
        )
    perm = rng.permutation(n_donors)
    hold_rows, train_rows = perm[:n_holdout], perm[n_holdout:]
    train, holdout = genotypes[train_rows], genotypes[hold_rows]
    train_pop = pop_idx[train_rows]

    n_records = config.n_records or len(train)
    # Synthetic records follow the training cohort's population mix.
    synth_pop = train_pop[rng.integers(0, len(train_pop), n_records)]
    if config.mode == "marginal":
        freq = _frequencies(train, train_pop, len(labels), config.epsilon, rng)
        synth = _marginal(freq, synth_pop, rng)
    else:
        synth = _blocks(train, train_pop, synth_pop, config.block_size, rng)

    util = utility(train, train_pop, synth, synth_pop, len(labels), rng)
    reid = reidentification_risk(synth, train, holdout)
    mem = membership_risk(synth, train, holdout, holdout, trials=membership_trials,
                          seed=config.seed + 1)
    source = {
        "n_donors": int(n_donors),
        "n_variants": int(genotypes.shape[1]),
        "n_training": int(len(train)),
        "n_holdout": int(len(holdout)),
        "populations": labels,
    }
    return TwinReport(
        config=config,
        genotypes=synth,
        populations=[labels[int(k)] for k in synth_pop],
        utility=util,
        reidentification=reid,
        membership=mem,
        source=source,
        limits=_limits(config, reid, mem),
    )


def sweep(
    genotypes: np.ndarray, populations: list[str], configs: list[TwinConfig], **kw
) -> list[dict]:
    """Build and evaluate several configurations, for the trade-off curve. Returns the reports'
    JSON without the records themselves."""
    return [build(genotypes, populations, c, **kw).to_json() for c in configs]


def default_sweep(n_variants: int) -> list[TwinConfig]:
    """The configurations the evaluation reports on: the private end, the useful end, and the
    deliberately broken end that shows the metrics can see a failure."""
    return [
        TwinConfig(mode="marginal", epsilon=1.0),
        TwinConfig(mode="marginal", epsilon=10.0),
        TwinConfig(mode="marginal", epsilon=None),
        TwinConfig(mode="blocks", block_size=max(1, n_variants // 32)),
        TwinConfig(mode="blocks", block_size=max(1, n_variants // 4)),
        # Block size at the variant count makes every record a verbatim copy. It is in the sweep as
        # a positive control: if the risk metrics do not scream here, they are not working.
        TwinConfig(mode="blocks", block_size=n_variants),
    ]


__all__ = [
    "MODES", "TwinConfig", "TwinReport", "build", "sweep", "default_sweep",
    "utility", "reidentification_risk", "membership_risk",
]
