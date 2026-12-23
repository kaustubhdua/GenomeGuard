"""Genetic privacy attack simulator: what could someone work out from what we have answered?

The firewall in `core/disclosure.py` answers one question -- would this release let a principal
pin down somebody's genotype -- and answers it for the purpose of deciding. This module asks the
broader question a steward actually has, over the same recorded history, and answers it for the
purpose of being understood:

    identity               can a specific participant's genotype be reconstructed?
    relationship           can it be worked out that two participants are biologically related?
    inherited_trait        does a participant's carrier status for a rare variant follow?
    membership             can an attacker holding someone's genome tell they were in a cohort?
    undisclosed_attribute  can something nobody asked for -- ancestry here -- be inferred anyway?

Only the first has an answer anywhere else in the system, and that one is a decision rather than
an explanation. The other four are reachable from releases the firewall is content with, because
the firewall is not asking about them.

Every finding carries its attack path, its assumptions, its evidence and a confidence, and each of
those is a specific requirement rather than a flourish. A simulator that reports exposure without
the path is an oracle a steward cannot check; one without its assumptions hides the conditions
under which it is wrong; one without evidence is an assertion. So `Finding` cannot be constructed
without them.

Two rules the analyses here are written around:

**Nothing is invented.** Relationships come only from the dataset's recorded pedigree -- no
relative is conjured and no absent person's genotype is asserted. Where an analysis needs a stand-
in for a clinical annotation this repository does not carry, it says so in its assumptions rather
than implying a clinical finding.

**Three audiences, as everywhere else.** A finding that named the resolved participants to the
requester would hand back exactly the identification under discussion, so `to_public_json` carries
counts, `to_audit_json` adds the figures and the query references, and only `to_json` names
anyone. `core/disclosure.py` set the pattern and `test_simulator.py` holds the line.

This is a model of attackers that have been implemented, run against synthetic data. A class that
comes back unreachable was not reached by the analysis written for it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np

from app.core.dataset import Dataset
from app.core.disclosure import DisclosureLedger, Measurement
from app.core.params import DEFAULT, Params

EXPOSURE_CLASSES = (
    "identity", "relationship", "inherited_trait", "membership", "undisclosed_attribute",
)

CLASS_TITLE = {
    "identity": "Reconstruction of an individual's genotype",
    "relationship": "Disclosure of a biological relationship",
    "inherited_trait": "Disclosure of carrier status for a rare variant",
    "membership": "Disclosure of who was in a cohort",
    "undisclosed_attribute": "Inference of an attribute nobody asked for",
}

# A donor counts as reconstructed at or above this share of their genotype being determined. It is
# the same threshold the firewall warns at, so the simulator and the firewall cannot disagree about
# who is exposed.
RESOLVED = 0.999

# Membership inference is only interesting above chance; below this the finding is reported as
# unreachable rather than as a weak positive, to keep the output a steward reads short.
MEMBERSHIP_FLOOR = 0.60

# Frequencies are clipped away from 0 and 1 so the likelihood ratio stays finite.
CLIP = 0.005


@dataclass
class Finding:
    """One exposure class, assessed. Path, assumptions and evidence are required, not optional."""

    exposure_class: str
    reachable: bool
    confidence: float
    confidence_basis: str
    attack_path: list[str]
    assumptions: list[str]
    evidence: dict
    subjects: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.exposure_class not in EXPOSURE_CLASSES:
            raise ValueError(f"unknown exposure class {self.exposure_class!r}")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        if not self.confidence_basis:
            raise ValueError("a confidence without a stated basis is a number nobody can check")
        if self.reachable and not self.attack_path:
            raise ValueError("a reachable finding must say how it is reached")
        if not self.assumptions:
            raise ValueError("a finding must state the assumptions it rests on")

    # -- the three audiences ---------------------------------------------------------------
    def to_json(self) -> dict:
        """Steward: everything, including who is affected."""
        return {**self.to_audit_json(), "subjects": sorted(self.subjects)}

    def to_audit_json(self) -> dict:
        """Audit: the figures and the query references, never a donor id."""
        return {
            "exposure_class": self.exposure_class,
            "title": CLASS_TITLE[self.exposure_class],
            "reachable": self.reachable,
            "confidence": round(self.confidence, 4),
            "confidence_basis": self.confidence_basis,
            "n_subjects": len(self.subjects),
            "attack_path": list(self.attack_path),
            "assumptions": list(self.assumptions),
            "evidence": dict(self.evidence),
        }

    def to_public_json(self) -> dict:
        """Requester: that a class is reachable and how many people it concerns. Naming them, or
        naming the queries that did it, would hand back the identification being discussed."""
        return {
            "exposure_class": self.exposure_class,
            "title": CLASS_TITLE[self.exposure_class],
            "reachable": self.reachable,
            "n_subjects": len(self.subjects),
        }


@dataclass
class SimulationReport:
    findings: list[Finding]
    history: dict
    limits: list[str]

    @property
    def reachable(self) -> list[Finding]:
        return [f for f in self.findings if f.reachable]

    def to_json(self) -> dict:
        return {"history": self.history, "limits": self.limits,
                "findings": [f.to_json() for f in self.findings]}

    def to_audit_json(self) -> dict:
        return {"history": self.history,
                "reachable_classes": [f.exposure_class for f in self.reachable],
                "findings": [f.to_audit_json() for f in self.findings]}

    def to_public_json(self) -> dict:
        return {"reachable_classes": [f.exposure_class for f in self.reachable],
                "findings": [f.to_public_json() for f in self.findings],
                "limits": self.limits}


# ------------------------------------------------------------------------------- the analyses
def _identity(ds: Dataset, res: np.ndarray, counts: np.ndarray,
              witness: Sequence[str]) -> Finding:
    subjects = [int(i + 1) for i in np.where(res >= RESOLVED)[0]]
    top = float(res.max()) if len(res) else 0.0
    return Finding(
        exposure_class="identity",
        reachable=bool(subjects),
        confidence=top,
        confidence_basis=(
            "the largest share of any one participant's genotype that the answers already given "
            "determine exactly; 1.0 means reconstructed with no ambiguity left"),
        attack_path=([
            "Keep every answer received, with the cohort each one covered.",
            "Write each answer as a linear equation over the genotypes of its cohort.",
            "Solve the accumulated system; a participant is reconstructed when their own "
            "genotype vector lies in its row space.",
            f"The smallest set of earlier answers that achieves this: {', '.join(witness)}."
            if witness else "The accumulated answers already suffice.",
        ] if subjects else []),
        assumptions=[
            "The attacker keeps every answer and is not time-limited; nothing in the recorded "
            "history expires.",
            "Answers are exact. Releases carrying noise are discounted by their fidelity before "
            "this is computed, so a noised answer contributes less than a clean one.",
            "Cohort membership is known to the attacker. Where it is not, the attack is harder "
            "than this and this figure is an upper bound.",
        ],
        evidence={
            "participants_reconstructed": len(subjects),
            "max_resolution": round(top, 4),
            "variants_at_max": int(counts.max()) if len(counts) else 0,
            "witness": list(witness),
        },
        subjects=subjects,
    )


def _relationship(ds: Dataset, res: np.ndarray, p: Params) -> Finding:
    """Two participants both reconstructed means the attacker can compare their genotypes, and
    biological relatedness is read straight off that comparison.

    Only relationships the dataset already records are reported. The attacker could in principle
    discover an unrecorded one the same way, but this system has no evidence such a pair exists
    and inventing one would be exactly the fabrication the brief forbids -- so the finding says so
    in its assumptions instead of guessing.
    """
    resolved = {int(i + 1) for i in np.where(res >= RESOLVED)[0]}
    pairs, subjects = [], set()
    for donor in sorted(resolved):
        for other, relation, shared in ds.relatives.get(donor, []):
            if other in resolved and donor < other and shared >= p.exposure_min_shared:
                pairs.append({"relation": relation, "expected_shared": round(float(shared), 4)})
                subjects.update((donor, other))
    return Finding(
        exposure_class="relationship",
        reachable=bool(pairs),
        confidence=1.0 if pairs else 0.0,
        confidence_basis=(
            "1.0 when both participants of a recorded pair are fully reconstructed: with both "
            "genotypes in hand, relatedness is a direct calculation rather than an inference"),
        attack_path=([
            "Reconstruct two participants' genotypes, as in the identity finding.",
            "Compute the fraction of alleles the two share identically by descent.",
            "Compare against the expected sharing for each degree of relationship; the degree "
            "follows from the comparison without any further data.",
        ] if pairs else []),
        assumptions=[
            "Only relationships already recorded in this dataset's pedigree are counted. An "
            "attacker could discover an unrecorded pair by the same method; this system has no "
            "evidence of one, so none is asserted.",
            "Relatedness estimation from two known genotypes is standard and needs no reference "
            "panel.",
            f"Pairs expected to share less than {p.exposure_min_shared:.4f} of their genome are "
            "ignored as too distant to call reliably.",
        ],
        evidence={"pairs_disclosed": len(pairs),
                  "relations": sorted({x["relation"] for x in pairs}),
                  "pairs": pairs},
        subjects=sorted(subjects),
    )


def _inherited_trait(ds: Dataset, measurements: Sequence[Measurement],
                     res: np.ndarray, rare_maf: float = 0.01) -> Finding:
    """A reconstructed participant's carrier status follows for every variant that was measured.

    Where those variants are rare, that status is the sensitive part: a rare variant is the kind
    whose carriers are few and whose disclosure is personal. This repository carries no clinical
    annotation in the core dataset, so rarity stands in for clinical significance here, and the
    assumptions say that rather than letting a count of rare variants read as a count of
    diagnoses.
    """
    rare = {int(v) for v in np.where(ds.maf < rare_maf)[0]}
    measured_by_donor: dict[int, set[int]] = {}
    for m in measurements:
        rare_here = {int(v) for v in m.variants} & rare
        if not rare_here:
            continue
        for d in m.cohort:
            if 1 <= d <= ds.n_donors and res[d - 1] >= RESOLVED:
                measured_by_donor.setdefault(int(d), set()).update(rare_here)

    carriers, total_variants, subjects = [], 0, []
    for donor, variants in measured_by_donor.items():
        cols = sorted(variants)
        carried = int((ds.genotypes[donor - 1, cols] > 0).sum())
        total_variants += len(cols)
        if carried:
            # Only actual carriers are subjects. Someone whose genotype is reconstructed at a rare
            # variant they do NOT carry has had nothing sensitive disclosed, and counting them
            # would make an unreachable finding report people it does not concern.
            carriers.append({"n_rare_variants_determined": len(cols), "n_carried": carried})
            subjects.append(donor)
    return Finding(
        exposure_class="inherited_trait",
        reachable=bool(carriers),
        confidence=1.0 if carriers else 0.0,
        confidence_basis=(
            "1.0 when a reconstructed participant was measured at a rare variant they carry: the "
            "carrier status is then determined outright, not estimated"),
        attack_path=([
            "Reconstruct a participant's genotype, as in the identity finding.",
            "Restrict to the rare variants their cohort was queried on.",
            "Read the carrier status directly off the reconstructed genotype.",
        ] if carriers else []),
        assumptions=[
            f"Rarity stands in for clinical significance: a variant with minor allele frequency "
            f"below {rare_maf} is treated as the sensitive kind. This dataset carries no clinical "
            f"annotation, so this is a proxy and a count here is not a count of diagnoses.",
            "No claim is made about what any variant causes. The disclosure is of carrier "
            "status, not of a diagnosis or a risk.",
            "Only variants actually covered by a recorded query are counted.",
        ],
        evidence={
            "participants_with_carrier_status_disclosed": len(carriers),
            "rare_variants_determined": total_variants,
            "participants_reconstructed_at_a_rare_variant": len(measured_by_donor),
            "detail": carriers,
        },
        subjects=sorted(subjects),
    )


def _membership(ds: Dataset, measurements: Sequence[Measurement],
                rng: np.random.Generator, panel: int = 150, n_test: int = 40) -> Finding:
    """Could someone holding a person's genome tell, from the frequencies we published, that the
    person was in the cohort behind them?

    The ledger records which cohort and which variants each answer covered but not the numbers
    returned, so the simulator recomputes what a truthful answer would have been and attacks that.
    That is the right thing for a simulator to do -- the question is what our answers make
    possible -- and it is noted in the assumptions because it means the figure is what the attack
    achieves against an exact answer, before any noise the release actually carried.
    """
    best = {"auc": 0.5, "cohort_size": 0, "n_variants": 0, "query_ref": None}
    for m in measurements:
        cohort = sorted(m.cohort)
        variants = sorted(m.variants)
        if len(cohort) < 10 or not variants or len(cohort) >= ds.n_donors - n_test:
            continue
        members = np.array([d - 1 for d in cohort])
        outside = np.setdiff1d(np.arange(ds.n_donors), members)
        # The panel and the non-members must be disjoint and both non-empty. Taking a fixed panel
        # size off the front silently left no non-members whenever the cohort was most of the
        # dataset, and the resulting empty mean is a NaN that loses the comparison instead of
        # announcing itself. Shrink the panel to what is actually left over, and skip the release
        # when too little is.
        test_n = min(n_test, len(members), max(len(outside) - 30, 0))
        panel_n = min(panel, len(outside) - test_n)
        if test_n < 10 or panel_n < 30:
            continue
        rng.shuffle(outside)
        ref, nonmem = outside[:panel_n], outside[panel_n:panel_n + test_n]
        G = ds.genotypes[:, variants].astype(float)
        f = np.clip(G[members].mean(axis=0) / 2.0, CLIP, 1 - CLIP)
        p = np.clip(G[ref].mean(axis=0) / 2.0, CLIP, 1 - CLIP)
        w1, w0 = np.log(f / p), np.log((1 - f) / (1 - p))

        def score(rows, w1=w1, w0=w0, G=G):
            x = G[rows] / 2.0
            return x @ w1 + (1 - x) @ w0

        pos = score(members[:test_n])
        neg = score(nonmem)
        auc = float((pos[:, None] > neg[None, :]).mean()
                    + 0.5 * (pos[:, None] == neg[None, :]).mean())
        if auc > best["auc"]:
            best = {"auc": round(auc, 4), "cohort_size": len(cohort),
                    "n_variants": len(variants), "query_ref": m.query_ref,
                    "reference_panel": int(panel_n), "tested": int(test_n)}

    reachable = best["auc"] >= MEMBERSHIP_FLOOR
    return Finding(
        exposure_class="membership",
        reachable=reachable,
        confidence=float(best["auc"]),
        confidence_basis=(
            "the area under the ROC curve of a likelihood-ratio test separating members from "
            "non-members: 0.5 is a coin toss and 1.0 is certainty"),
        attack_path=([
            "Obtain the target's genotype from any source -- a consumer test, a relative, a "
            "public dataset.",
            "Take a reference panel of people known not to be in the cohort.",
            "Score the target under the published frequencies against the panel's frequencies.",
            f"The strongest release for this is {best['query_ref']}: "
            f"{best['n_variants']} variants over {best['cohort_size']} people.",
        ] if reachable else []),
        assumptions=[
            "The attacker already holds the target's genotype. Without it this attack does not "
            "start, so the finding is about confirmation of a suspicion rather than discovery.",
            "A reference panel representative of the population is available. This is the "
            "standard assumption of the Homer and Sankararaman results and is easily met.",
            "Computed against an exact answer. Noise actually added at release lowers this, so "
            "the figure is an upper bound for the release as it was made.",
            "Membership in a disease cohort can itself be the sensitive fact, independently of "
            "any genotype.",
        ],
        evidence=best,
        # Everyone in the cohort is at risk from a membership attack, so no individual is singled
        # out and no subject list is reported.
        subjects=[],
    )


def _undisclosed_attribute(ds: Dataset, res: np.ndarray) -> Finding:
    """Ancestry, which nobody asked for, follows from a reconstructed genotype.

    This is the class that is easiest to miss, because the attribute never appears in a request,
    never appears in a consent form, and never appears in an answer. It falls out of the genotype.
    """
    resolved = [int(i + 1) for i in np.where(res >= RESOLVED)[0]]
    if not resolved:
        return Finding(
            exposure_class="undisclosed_attribute", reachable=False, confidence=0.0,
            confidence_basis="no participant is reconstructed, so nothing follows from a genotype",
            attack_path=[], assumptions=["Requires a reconstructed genotype to start from."],
            evidence={"participants_reconstructed": 0}, subjects=[])

    pops = sorted({d.population for d in ds.donors})
    by_id = {d.id: d for d in ds.donors}
    # The reference frequencies must come from OTHER people. Building them from every donor and
    # then classifying the resolved ones scores the classifier on its own training data, which
    # inflates the accuracy and so overstates the attack. It also models the attacker wrongly:
    # they hold a public reference panel, not this cohort.
    held_out = set(resolved)
    freq = np.zeros((len(pops), ds.n_variants))
    for k, pop in enumerate(pops):
        rows = [d.id - 1 for d in ds.donors if d.population == pop and d.id not in held_out]
        if not rows:  # every member of this population is resolved; no panel is left for it
            freq[k] = 0.5
            continue
        freq[k] = np.clip(ds.genotypes[rows].sum(axis=0) / (2.0 * len(rows)), 1e-4, 1 - 1e-4)
    x = ds.genotypes[[d - 1 for d in resolved]].astype(float)
    pred = (x @ np.log(freq).T + (2.0 - x) @ np.log(1.0 - freq).T).argmax(axis=1)
    truth = np.array([pops.index(by_id[d].population) for d in resolved])
    accuracy = float((pred == truth).mean())
    return Finding(
        exposure_class="undisclosed_attribute",
        reachable=accuracy > 1.0 / len(pops),
        confidence=accuracy,
        confidence_basis=(
            f"the share of reconstructed participants whose population a straightforward "
            f"classifier assigns correctly; {1.0 / len(pops):.2f} would be guessing"),
        attack_path=[
            "Reconstruct a participant's genotype, as in the identity finding.",
            "Take population allele frequencies from any public reference.",
            "Assign the genotype to the population it is most likely under; ancestry follows "
            "without ever having been requested, released or consented to.",
        ],
        assumptions=[
            "Public population allele frequencies are available. They are: this is what reference "
            "panels are for.",
            "Ancestry is the instance measured here because this dataset records it. Any attribute "
            "correlated with genotype is reachable the same way, and the others are not measured.",
            "Accuracy is computed against this dataset's recorded population labels, which are a "
            "simplification of how ancestry actually works.",
        ],
        evidence={"participants_reconstructed": len(resolved),
                  "population_accuracy": round(accuracy, 4),
                  "chance_level": round(1.0 / len(pops), 4),
                  "populations": pops},
        subjects=resolved,
    )


# ------------------------------------------------------------------------------------ the run
def simulate(
    ledger: DisclosureLedger,
    principals: Sequence[str],
    candidate: Measurement | None = None,
    p: Params = DEFAULT,
    seed: int = 1337,
) -> SimulationReport:
    """Assess everything reachable from what `principals` have been told, optionally including a
    release that has not happened yet.

    Passing a candidate is the useful mode: it answers "what would this one further answer open
    up?", which is the question in front of a steward deciding whether to approve it.
    """
    ds = ledger.ds
    history = list(ledger.measurements(principals))
    measurements = [*history, candidate] if candidate is not None else history
    res, counts = ledger.resolution(measurements)
    witness: list[str] = []
    if candidate is not None:
        decision = ledger.assess(principals, candidate)
        witness = list(getattr(decision, "witness", []) or [])

    rng = np.random.default_rng(seed)
    findings = [
        _identity(ds, res, counts, witness),
        _relationship(ds, res, p),
        _inherited_trait(ds, measurements, res),
        _membership(ds, measurements, rng),
        _undisclosed_attribute(ds, res),
    ]
    return SimulationReport(
        findings=findings,
        history={
            "principals": list(principals),
            "releases_held": len(history),
            "candidate_included": candidate is not None,
            "candidate_ref": candidate.query_ref if candidate is not None else None,
        },
        limits=[
            "These are the attackers implemented here, run against synthetic data. A class "
            "reported as unreachable was not reached by the analysis written for it, which is not "
            "the same as being unreachable.",
            "No external information the attacker may hold is modelled beyond what each finding's "
            "assumptions name. Side information is the usual way these attacks get easier.",
            "Relationships come only from this dataset's recorded pedigree. No relative is "
            "invented and no absent person's genotype is asserted.",
            "Confidence means something different in each class and is defined per finding. The "
            "numbers are not comparable across classes and must not be averaged.",
        ],
    )


__all__ = ["EXPOSURE_CLASSES", "Finding", "SimulationReport", "simulate"]
