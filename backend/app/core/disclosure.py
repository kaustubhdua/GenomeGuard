"""Cumulative disclosure firewall: a persistent, relational knowledge state (section 7.8).

WHY THIS EXISTS (the gap this module closes)
--------------------------------------------
`app.core.anomaly` scores *behaviour* inside a sliding 15-minute, in-process window: query rate,
near-duplicates, shrinking cohorts, and PAIRWISE cohort differencing. That design has four limits
which this project's own reproducible evaluation documents (docs/eval-results.json, "triangulation"):

    gap between queries | frozen_rate | smallest answered cohort
      5 s .. 120 s      |    1.00     |   59 .. 76
      600 s             |    0.00     |   64
    1200 s  (> window)  |    0.00     |   22.5
    monitor OFF         |    0.00     |   22.5

  1. WINDOW. At a 20-minute spacing the attacker reaches exactly the same smallest cohort (22.5)
     as with the monitor switched off: waiting defeats every detector.
  2. VOLATILITY. The window lives in `AnomalyMonitor.events`, an in-memory deque. A restart erases
     the history; only existing freezes are restored.
  3. PAIRWISE ONLY. `_differencing` compares the new cohort against each earlier cohort one at a
     time. Three or more individually-innocuous cohorts whose *combination* isolates a donor
     (C1 = A+B+C, C2 = A+B, C3 = A) are invisible to a pairwise rule when no single pair differs
     by less than k_min.
  4. BEHAVIOURAL, NOT EPISTEMIC. It asks "does this look like probing?", never "what does this
     requester now know, about whom?", so it cannot answer either question a steward actually has:
     which earlier disclosures created the risk, and which people are exposed.

WHAT THIS MODULE DOES INSTEAD
-----------------------------
It maintains, per principal (a requester, or a COALITION of requesters analysed jointly), a
lifetime, persisted KNOWLEDGE STATE: not a counter of suspicious events, but a record of which
linear measurements of the cohort's genotypes that principal has actually been given.

Every answered aggregate query is a linear measurement. A count over cohort C at variant v is

    sum_{d in C} g[d, v] = k        i.e.   <1_C, g[:, v]> = k

so the principal's accumulated knowledge about column v is the ROW SPACE of the indicator vectors
1_C of every cohort it has been answered for, restricted to the queries that covered v. Donor D's
genotype at v is fully determined exactly when the unit vector e_D lies in that row space -- which
is the general, any-length form of the differencing attack, not the pairwise special case.

The quantity this module tracks is therefore, per (principal, donor, variant):

    resolution = || proj_rowspace(e_D) ||^2  in [0, 1]

0 means the accumulated answers say nothing about that donor at that variant; 1 means they pin the
genotype exactly; values between are partial constraint. It is computed for ALL donors at once from
an orthonormal basis Q of the row space, because the projection's squared norm is just the squared
column norm of Q:

    || proj(e_D) ||^2 = || Q[:, D] ||^2

See `_resolution_from_rows`. This is exact linear algebra, not a heuristic score, and it is the
reason a 20-minute spacing buys the attacker nothing: the row space does not forget.

RECORD-LEVEL releases are handled separately and are not linear measurements: releasing a genotype
row IS the genotype, so resolution is 1 for the released donors at the released variants.

RELATIONAL PROPAGATION (the "relatives who never consented" half)
-----------------------------------------------------------------
Genotypes of relatives are correlated, so resolving a donor partially resolves their relatives.
For a relative R of subject D expected to share a fraction phi of their genome (from the pedigree
in `app.data.pedigree`; 0.5 parent/child/sibling, 0.125 first cousin, ...):

    exposure(R) <= attenuation * phi * resolution(D)

This is an UPPER BOUND under an explicitly stated model -- expected-average kinship, treating the
shared fraction as the share of a relative's genome that a subject's resolved genotype can speak
to. It is a simulation for governance purposes, NOT a forecast about any real person or database,
and it never asserts a relative's actual genotype. Nothing here infers that an unregistered person
exists or is related to anyone: propagation runs only over relationships already recorded in the
dataset's own pedigree.

PROTECTION FIDELITY
-------------------
A binned or noised answer does not pin a count exactly. Each recorded measurement carries a
`fidelity` in (0, 1]: 1.0 for an exact count, lower when the transform ladder binned or noised it
(`fidelity_from_protections`). A donor's resolution is scaled by the fidelity of the measurements
that resolve them, so protected releases accumulate knowledge more slowly. The mapping from noise
scale to fidelity is a documented modelling choice, not a differential-privacy guarantee.

DECISIONS
---------
`DisclosureLedger.assess()` evaluates a CANDIDATE release against the stored state and returns the
marginal effect: which donors (and which of their relatives) would cross the configured exposure
thresholds if the release were answered, and -- for each of those -- a minimal WITNESS: the
smallest subset of earlier queries whose combination with the candidate isolates them. That
witness is the explanation a steward needs ("these three earlier approvals created this risk"),
and it is derived, not narrated.

The ledger decides nothing on its own. It reports; `app.service` composes its verdict with consent,
risk and the anomaly monitor, exactly as it already composes the others.

Honest limits, stated plainly:
  * `resolution` models an attacker who solves the linear system exactly. Real attackers also use
    external linkage data (surname inference, public relatives); none of that is modelled here.
  * Fidelity is a monotone, hand-chosen map from noise/binning to "how exactly is the count known".
    It is not an epsilon and composes nothing formally.
  * Kinship propagation uses expected averages; real sharing varies, and distant cousins may share
    nothing detectable.
  * The state is per dataset. Cross-dataset composition is not modelled.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

import numpy as np

from app.core.dataset import Dataset
from app.core.kinship import SharingBand, sharing_band
from app.core.params import DEFAULT, Params

# A measurement is kept only if it is at least this informative, to bound state growth.
_EPS = 1e-9

#: Levels whose answers are linear measurements of the genotype columns.
AGGREGATE_LEVELS = frozenset({"boolean", "count", "frequency"})

#: Actions `assess()` can return. There is deliberately no "delay": deferring a request would
#: imply the answer becomes safe with the passage of time, and under this model it does not -- the
#: row space does not decay, so a delayed query is exactly as disclosive whenever it is answered.
#: `app.service` still accepts a "delay" verdict defensively, but nothing produces one.
ACTIONS = ("allow", "generalize", "block")


@dataclass(frozen=True)
class DisclosureConfig:
    """Thresholds for the cumulative firewall.

    `block_resolution` is the share of a donor's genotype identity the accumulated answers are
    allowed to pin down before a new release is refused. 1.0 would mean "only refuse once the
    genotype is fully determined", which is too late; the default refuses once the accumulated
    answers resolve most of a donor.
    """

    warn_resolution: float = 0.40
    generalize_resolution: float = 0.60
    block_resolution: float = 0.85
    #: A relative's modelled exposure is attenuated by this factor on top of the shared fraction.
    relative_attenuation: float = 1.0
    #: Relatives who might share less than this are not modelled (third cousins ~ 0.0078).
    min_shared: float = 0.0078
    #: Quantile of realised sharing used as the privacy bound. Realised sharing varies around the
    #: pedigree's expectation, and the relatives who matter are the ones who share more than
    #: expected, so the bound sits on the upper tail rather than on the average.
    sharing_quantile: float = 0.95
    #: Exposure at which a non-consenting relative is reported as materially exposed.
    relative_block_exposure: float = 0.50
    #: Cap on recorded measurements per principal, oldest dropped first.
    max_measurements: int = 512
    #: Largest witness subset searched when explaining a crossing.
    max_witness: int = 8

    @classmethod
    def from_params(cls, p: Params | None = None) -> DisclosureConfig:
        p = p or DEFAULT
        return cls(min_shared=p.exposure_min_shared)


def fidelity_from_protections(
    n: int,
    n_variants: int,
    bin_width: float | None,
    epsilon: float | None,
    p: Params = DEFAULT,
) -> float:
    """How exactly a protected answer pins the underlying allele count, in (0, 1].

    An exact count has fidelity 1. Binning and Laplace noise blur it; we express the blur as a
    standard deviation in ALLELE COUNTS and compare it with the smallest carrier count that the
    risk estimator already treats as identifying (`min_carriers_high`). The mapping

        fidelity = 1 / (1 + sigma / min_carriers_high)

    is monotone, bounded, and reaches 0.5 when the blur equals that carrier threshold. It is a
    governance heuristic, deliberately simple and auditable -- not a privacy guarantee.
    """
    if n <= 0:
        return 1.0
    var = 0.0
    if bin_width:
        # A frequency bin of width w is an allele-count bin of width 2nw; uniform quantisation.
        var += (bin_width * 2.0 * n) ** 2 / 12.0
    if epsilon and n_variants:
        scale = p.allele_count_sensitivity * n_variants / epsilon  # b = 2V/eps, as in transform.py
        var += 2.0 * scale**2  # Laplace variance
    if var <= 0.0:
        return 1.0
    sigma = math.sqrt(var)
    return float(1.0 / (1.0 + sigma / max(p.min_carriers_high, 1)))


@dataclass(frozen=True)
class Measurement:
    """One answered release, recorded as a linear measurement of the genotype matrix.

    `cohort` holds donor ids (not row indices). `variants` is the set of released variant indices.
    `fidelity` is how exactly the answer pins the count. `record_level` marks releases that handed
    over genotype rows outright rather than an aggregate.
    """

    query_ref: str
    cohort: frozenset[int]
    variants: frozenset[int]
    fidelity: float = 1.0
    record_level: bool = False
    ts: float = 0.0

    def to_json(self) -> dict:
        return {
            "query_ref": self.query_ref,
            "cohort": sorted(self.cohort),
            "variants": sorted(self.variants),
            "fidelity": self.fidelity,  # full precision: rounding here changes resolutions
            "record_level": self.record_level,
            "ts": self.ts,
        }

    @classmethod
    def from_json(cls, d: dict) -> Measurement:
        return cls(
            query_ref=str(d["query_ref"]),
            cohort=frozenset(int(x) for x in d.get("cohort", ())),
            variants=frozenset(int(x) for x in d.get("variants", ())),
            fidelity=float(d.get("fidelity", 1.0)),
            record_level=bool(d.get("record_level", False)),
            ts=float(d.get("ts", 0.0)),
        )


def _resolution_from_rows(rows: np.ndarray, n_donors: int) -> np.ndarray:
    """Squared norm of each unit vector's projection onto the row space of `rows`.

    Returns a length-`n_donors` array in [0, 1]. Entry D is 1.0 exactly when e_D lies in the row
    space, i.e. when the accumulated answers determine donor D's genotype at the variant in
    question. Computed from an orthonormal basis of the row space in one SVD:
    ||proj(e_D)||^2 = ||Q[:, D]||^2.
    """
    if rows.size == 0:
        return np.zeros(n_donors)
    # Economy SVD: right singular vectors with non-negligible singular values span the row space.
    _u, s, vt = np.linalg.svd(np.asarray(rows, dtype=float), full_matrices=False)
    tol = max(rows.shape) * (s[0] if s.size else 0.0) * np.finfo(float).eps
    q = vt[s > max(tol, _EPS)]
    if q.size == 0:
        return np.zeros(n_donors)
    return np.clip((q**2).sum(axis=0), 0.0, 1.0)


@dataclass
class PrincipalState:
    """Everything one principal has been told about one dataset."""

    principal: str
    measurements: list[Measurement] = field(default_factory=list)

    def add(self, m: Measurement, cap: int) -> None:
        self.measurements.append(m)
        if len(self.measurements) > cap:
            del self.measurements[: len(self.measurements) - cap]

    def to_json(self) -> dict:
        return {"principal": self.principal,
                "measurements": [m.to_json() for m in self.measurements]}

    @classmethod
    def from_json(cls, d: dict) -> PrincipalState:
        return cls(str(d.get("principal", "")),
                   [Measurement.from_json(x) for x in d.get("measurements", ())])


@dataclass
class SubjectExposure:
    """How far the accumulated answers resolve one person."""

    donor_id: int
    resolution: float
    variants: int  # how many released variants reach this resolution
    direct: bool  # True: this person was in the queried cohorts. False: exposed only as a relative
    via: int | None = None  # the subject whose resolution propagated here
    relation: str | None = None
    #: The sharing fraction this exposure was computed from: the band's upper quantile, not the
    #: pedigree average, because a privacy bound belongs on the tail. See `band`.
    shared: float | None = None
    #: How much the two might actually share, given that realised sharing varies around the
    #: pedigree's expectation. None for a directly queried subject, who is not a relative.
    band: SharingBand | None = None

    def to_json(self) -> dict:
        out = {
            "donor_id": self.donor_id,
            "resolution": round(self.resolution, 4),
            "variants": self.variants,
            "direct": self.direct,
        }
        if not self.direct:
            out.update(via=self.via, relation=self.relation,
                       shared=round(self.shared, 4) if self.shared is not None else None)
            # Both figures, never just the one: the gap between them IS the uncertainty, and for
            # a distant relative the upper quantile is several times the average.
            if self.band is not None:
                out["sharing"] = self.band.to_json()
        return out


@dataclass
class DisclosureAssessment:
    """The marginal effect of answering one candidate release."""

    action: str
    max_resolution: float
    prior_max_resolution: float
    crossings: list[SubjectExposure]
    relatives: list[SubjectExposure]
    witness: list[str]
    reasons: list[str]
    measurements_considered: int

    def to_json(self) -> dict:
        return {
            "action": self.action,
            "max_resolution": round(self.max_resolution, 4),
            "prior_max_resolution": round(self.prior_max_resolution, 4),
            "crossings": [c.to_json() for c in self.crossings],
            "relatives_exposed": [r.to_json() for r in self.relatives],
            "witness": list(self.witness),
            "reasons": list(self.reasons),
            "measurements_considered": self.measurements_considered,
            "model": (
                "cumulative linear-measurement knowledge state; kinship propagation uses "
                "expected-average shared DNA and is a simulation, not a forecast"
            ),
        }

    def to_audit_json(self) -> dict:
        """The hash-chained audit view: the numbers a reviewer needs, with no donor identifiers.

        The audit log is readable by every steward and is exported in evidence packs, so it carries
        no donor ids. `witness` holds request references, which identify queries rather than
        people, and is what makes a recorded decision reconstructable.
        """
        return {
            "action": self.action,
            "reasons": list(self.reasons),
            "max_resolution": round(self.max_resolution, 4),
            "prior_max_resolution": round(self.prior_max_resolution, 4),
            "subjects_affected": len(self.crossings),
            "relatives_affected": len(self.relatives),
            "witness": list(self.witness),
            "measurements_considered": self.measurements_considered,
        }

    def to_public_json(self) -> dict:
        """The requester-facing view: why their request was restricted, and nothing more.

        Telling a requester WHICH donors their queries resolve, or which relatives that exposes,
        would hand them precisely the identification the firewall just refused -- and naming the
        earlier queries of a coalition partner would leak that partner's activity. So this view
        carries the decision, the reasons and counts only: no donor identifiers, no relationships,
        no resolution figures and no witness. The full assessment goes to the steward record.
        """
        return {
            "action": self.action,
            "reasons": list(self.reasons),
            "subjects_affected": len(self.crossings),
            "relatives_affected": len(self.relatives),
            "prior_disclosures_considered": self.measurements_considered,
            "explanation": (
                "This request was assessed against what has already been released to you. "
                "Details of who would be affected are available to a data steward only."
            ),
        }


class DisclosureLedger:
    """Lifetime cumulative disclosure state, keyed by principal.

    A principal is normally one requester id rendered as a string, but a steward can analyse a
    COALITION by passing several requesters under one principal key (see `coalition_of`), which is
    how two cooperating institutions are evaluated jointly.
    """

    def __init__(self, ds: Dataset, cfg: DisclosureConfig | None = None,
                 p: Params | None = None) -> None:
        self.ds = ds
        self.cfg = cfg or DisclosureConfig.from_params(p)
        self.p = p or DEFAULT
        self._states: dict[str, PrincipalState] = {}

    # ---- state ---------------------------------------------------------------------------
    def state(self, principal: str) -> PrincipalState:
        st = self._states.get(principal)
        if st is None:
            st = PrincipalState(principal)
            self._states[principal] = st
        return st

    def measurements(self, principals: Sequence[str]) -> list[Measurement]:
        """Every measurement held by any of `principals`, oldest first (coalition union)."""
        out: list[Measurement] = []
        for key in principals:
            out.extend(self._states.get(key, PrincipalState(key)).measurements)
        out.sort(key=lambda m: m.ts)
        return out

    def record(self, principal: str, m: Measurement) -> None:
        self.state(principal).add(m, self.cfg.max_measurements)

    def forget(self, principal: str) -> None:
        """Human action (consent withdrawal handling, or a reset after review)."""
        self._states.pop(principal, None)

    def to_json(self) -> dict:
        return {k: v.to_json() for k, v in self._states.items()}

    def load_json(self, blob: dict) -> None:
        self._states = {k: PrincipalState.from_json(v) for k, v in (blob or {}).items()}

    # ---- the core computation --------------------------------------------------------------
    def resolution(self, measurements: Sequence[Measurement]) -> tuple[np.ndarray, np.ndarray]:
        """Per-donor resolution and the number of variants reaching it.

        Measurements are grouped by variant: a donor is only resolved at a variant by the queries
        that actually covered that variant. The reported resolution per donor is the maximum over
        variants (the best the principal has done on that person anywhere), and `counts` says at
        how many variants that maximum is attained.
        """
        n = self.ds.n_donors
        best = np.zeros(n)
        counts = np.zeros(n, dtype=int)
        if not measurements:
            return best, counts

        # Record-level releases hand over the genotype itself: resolution 1 for those donors.
        for m in measurements:
            if m.record_level and m.variants:
                for d in m.cohort:
                    if 1 <= d <= n:
                        best[d - 1] = 1.0
                        counts[d - 1] = max(counts[d - 1], len(m.variants))

        # Aggregate releases: build the row space per variant from the cohorts that covered it.
        by_variant: dict[int, list[Measurement]] = {}
        for m in measurements:
            if m.record_level:
                continue
            for v in m.variants:
                by_variant.setdefault(v, []).append(m)

        # Distinct cohort+fidelity signatures repeat across variants; cache by signature so a
        # 3000-variant release costs one SVD, not three thousand.
        cache: dict[tuple, np.ndarray] = {}
        per_variant: list[np.ndarray] = []
        for _v, ms in by_variant.items():
            sig = tuple(sorted((tuple(sorted(m.cohort)), round(m.fidelity, 6)) for m in ms))
            res = cache.get(sig)
            if res is None:
                rows = np.zeros((len(ms), n))
                fid = min(m.fidelity for m in ms)
                for i, m in enumerate(ms):
                    idx = [d - 1 for d in m.cohort if 1 <= d <= n]
                    if idx:
                        rows[i, idx] = 1.0
                # A blurred count constrains less than an exact one. Scaling each row by its
                # fidelity would not change the row SPACE, so fidelity is applied to the result:
                # a donor resolved only through low-fidelity answers is reported as less resolved.
                res = _resolution_from_rows(rows, n) * float(fid)
                cache[sig] = res
            per_variant.append(res)
            best = np.maximum(best, res)

        # `counts` is for the explanation only: at how many released variants does this donor sit
        # at (or within rounding of) their best resolution.
        best = np.clip(best, 0.0, 1.0)
        for res in per_variant:
            counts += ((res >= best - 1e-9) & (best > 0)).astype(int)
        for m in measurements:
            if m.record_level:
                for d in m.cohort:
                    if 1 <= d <= n and best[d - 1] >= 1.0 - 1e-9:
                        counts[d - 1] = max(int(counts[d - 1]), len(m.variants))
        return best, counts

    # ---- relatives ---------------------------------------------------------------------------
    def propagate(self, res: np.ndarray) -> list[SubjectExposure]:
        """Modelled exposure of registry members who were NOT themselves queried.

        Only relationships already recorded in the dataset's pedigree are traversed; no relative is
        invented and no genotype is asserted.
        """
        n = self.ds.n_donors
        subjects = {int(i + 1) for i in np.where(res > 0)[0]}
        out: dict[int, SubjectExposure] = {}
        for s in subjects:
            base = float(res[s - 1])
            if base <= 0:
                continue
            for other, relation, shared in self.ds.relatives.get(s, []):
                if not (1 <= other <= n):
                    continue
                if res[other - 1] > 0:
                    continue  # directly queried: reported as a direct subject, not a relative
                band = sharing_band(str(relation), float(shared),
                                    quantile=self.cfg.sharing_quantile)
                # Filtered on the same quantity the bound uses. Filtering on the pedigree average
                # while bounding on the upper quantile would drop the very relatives whose
                # realised sharing is most likely to exceed the threshold.
                if band.upper < self.cfg.min_shared:
                    continue
                exposure = self.cfg.relative_attenuation * band.upper * base
                prev = out.get(other)
                if prev is None or exposure > prev.resolution:
                    out[other] = SubjectExposure(
                        donor_id=int(other), resolution=exposure, variants=0, direct=False,
                        via=int(s), relation=str(relation), shared=band.upper, band=band)
        return sorted(out.values(), key=lambda e: -e.resolution)

    # ---- witness -------------------------------------------------------------------------
    def _witness(self, history: Sequence[Measurement], candidate: Measurement,
                 donor_id: int) -> list[str]:
        """Smallest subset of earlier measurements that, with `candidate`, resolves `donor_id`.

        Greedy minimisation: start from every earlier measurement that covers a variant shared with
        the candidate and drop them one at a time while the donor stays resolved. The result is the
        set a steward is shown, so it must be minimal and real, not illustrative.
        """
        target = max(self.cfg.block_resolution, self.cfg.generalize_resolution)
        relevant = [m for m in history if m.variants & candidate.variants or m.record_level]
        if not relevant:
            return [candidate.query_ref]

        def resolves(subset: Sequence[Measurement]) -> bool:
            res, _ = self.resolution([*subset, candidate])
            return bool(res[donor_id - 1] >= target - 1e-9)

        if not resolves(relevant):
            return [candidate.query_ref]
        keep = list(relevant)
        for m in list(relevant):
            trial = [x for x in keep if x is not m]
            if resolves(trial):
                keep = trial
            if len(keep) <= 1:
                break
        refs = [m.query_ref for m in keep[-self.cfg.max_witness:]]
        refs.append(candidate.query_ref)
        return refs

    # ---- the public check ----------------------------------------------------------------
    def assess(
        self,
        principals: Sequence[str],
        candidate: Measurement,
    ) -> DisclosureAssessment:
        """Evaluate a candidate release against everything `principals` already know.

        Returns the action the firewall recommends and, when a threshold is crossed, the people
        affected and the minimal set of earlier queries responsible. Records nothing: call
        `record()` separately once the release is actually answered.
        """
        history = self.measurements(principals)
        prior_res, _ = self.resolution(history)
        post_res, post_counts = self.resolution([*history, candidate])

        cfg = self.cfg
        reasons: list[str] = []

        # The firewall judges the MARGINAL effect of this release. A donor who is already resolved
        # cannot be un-resolved by refusing a query that tells the principal nothing further, so
        # only donors whose resolution actually rises are counted as crossings. Comparing global
        # maxima instead would wave every later release through once any one donor reached 1.0.
        gain = post_res - prior_res
        advanced = gain > 1e-9

        crossings: list[SubjectExposure] = []
        for i in np.where(advanced & (post_res >= cfg.warn_resolution))[0]:
            crossings.append(SubjectExposure(
                donor_id=int(i + 1), resolution=float(post_res[i]),
                variants=int(post_counts[i]), direct=True))
        crossings.sort(key=lambda c: -c.resolution)

        max_post = float(post_res.max()) if post_res.size else 0.0
        max_prior = float(prior_res.max()) if prior_res.size else 0.0
        # The highest resolution this release is responsible for advancing.
        max_advanced = float(post_res[advanced].max()) if advanced.any() else 0.0

        relatives = [r for r in self.propagate(np.where(advanced, post_res, 0.0))
                     if r.resolution >= cfg.relative_block_exposure * 0.5]

        action = "allow"
        if max_advanced >= cfg.block_resolution:
            action = "block"
            reasons.append("cumulative_resolution_block")
        elif max_advanced >= cfg.generalize_resolution:
            action = "generalize"
            reasons.append("cumulative_resolution_generalize")
        elif max_advanced >= cfg.warn_resolution:
            reasons.append("cumulative_resolution_warn")

        if any(r.resolution >= cfg.relative_block_exposure for r in relatives):
            reasons.append("relative_exposure_high")
            if action == "allow":
                action = "generalize"

        if not advanced.any():
            # Repeating a question teaches the principal nothing: the row space is unchanged.
            reasons.append("no_marginal_disclosure")

        witness: list[str] = []
        if action in ("block", "generalize") and crossings:
            witness = self._witness(history, candidate, crossings[0].donor_id)

        return DisclosureAssessment(
            action=action,
            max_resolution=max_post,
            prior_max_resolution=max_prior,
            crossings=crossings[:20],
            relatives=relatives[:20],
            witness=witness,
            reasons=reasons,
            measurements_considered=len(history),
        )


def coalition_of(requester_ids: Iterable[int]) -> list[str]:
    """Principal keys for a set of requesters analysed jointly."""
    return [str(int(r)) for r in sorted(set(requester_ids))]


def measurement_from_release(
    query_ref: str,
    donor_ids: Iterable[int],
    variant_idx: Iterable[int],
    level: str,
    *,
    bin_width: float | None = None,
    epsilon: float | None = None,
    ts: float = 0.0,
    p: Params = DEFAULT,
) -> Measurement:
    """Build the ledger entry for a release the service has decided to answer."""
    cohort = frozenset(int(d) for d in donor_ids)
    variants = frozenset(int(v) for v in variant_idx)
    record = level == "record"
    fid = 1.0 if record else fidelity_from_protections(
        len(cohort), len(variants), bin_width, epsilon, p)
    return Measurement(query_ref=query_ref, cohort=cohort, variants=variants,
                       fidelity=fid, record_level=record, ts=ts)
