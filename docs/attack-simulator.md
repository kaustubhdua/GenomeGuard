# Genetic privacy attack simulator

What could someone work out from what we have already answered? Engine in
`backend/app/core/simulator.py`, service method `simulate_exposure`, route
`POST /requesters/{id}/simulate-exposure` (steward only), page `#/simulator`.

## 1. What already existed, and what was missing

The repository was not short of attack code. The honest accounting:

| exposure class | what existed before | what was missing |
|---|---|---|
| individual identity | `disclosure.assess` (online, as a decision), `redteam/attacks.differencing_attack` (offline) | an explanation rather than a verdict |
| biological relationship | `disclosure.propagate` and `/requests/{id}/exposure` — both propagate risk along a *known* pedigree | whether the relationship itself becomes inferable |
| inherited trait | — | everything |
| dataset membership | `redteam/attacks.membership_inference`, `twin.membership_risk` | both offline, neither over a requester's actual history |
| undisclosed attribute | — | everything |

So two classes had nothing at all, one had the opposite of what was needed, and the two that were
covered were covered offline. Nothing anywhere answered the brief's actual requirement: **explain
the attack path, the assumptions, the confidence and the evidence.**

`disclosure.assess` is deliberately not that. It answers one question — would this release let a
principal pin somebody down — and answers it in order to *decide*. A decision needs to be fast and
narrow. An explanation needs to be broad and checkable. Merging them would have made both worse.

## 2. The five analyses

Each is a real computation over the recorded history, not a narrative.

| class | the analysis | confidence means |
|---|---|---|
| `identity` | row-space resolution over all recorded measurements (shared with the firewall, so the two cannot disagree about who is exposed) | share of a genotype determined exactly |
| `relationship` | pairs where **both** sides are reconstructed, intersected with the recorded pedigree | 1.0 once both genotypes are in hand, since relatedness is then a direct calculation |
| `inherited_trait` | rare variants a reconstructed participant was measured at **and** carries | 1.0 — carrier status is determined, not estimated |
| `membership` | Sankararaman-style likelihood ratio against a reference panel of non-members | AUC separating members from non-members |
| `undisclosed_attribute` | population assignment from a reconstructed genotype, against a panel of *other* people | share assigned correctly, against chance |

Three rules the code is written around:

**Nothing is invented.** Relationships come only from the recorded pedigree. An attacker could
discover an unrecorded pair by the same method; this system has no evidence one exists, so none is
asserted — the finding says so in its assumptions instead of guessing.

**No unsupported medical claim.** This repository carries no clinical annotation in the core
dataset, so rarity stands in for clinical significance. That is stated in the finding's
assumptions, and a test asserts the output never lets a count of rare variants read as a count of
diagnoses.

**A finding must be checkable.** `Finding.__post_init__` refuses to construct one that is reachable
with no attack path, one with no assumptions, or one whose confidence has no stated basis. A
simulator that reports exposure without the path is an oracle a steward cannot check; without its
assumptions it hides the conditions under which it is wrong; without evidence it is an assertion.

## 3. The audience boundary

Three projections, as everywhere else in this system — see
[cumulative-disclosure.md](cumulative-disclosure.md) for where the pattern came from.

| projection | carries | withheld because |
|---|---|---|
| `to_public_json` | class, reachable, count | naming the resolved participants hands back the identification under discussion; naming the responsible queries exposes a coalition partner's activity |
| `to_audit_json` | figures, path, assumptions, evidence, query refs | the audit trail must reconstruct the decision, and `test_donor.py` fails if a donor id reaches it |
| `to_json` | everything, including who | steward only, behind the admin key |

The route is admin-only for this reason and not merely by convention.

## 4. Two results worth stating

**A single ordinary aggregate already discloses membership.** One frequency release over 120
people reconstructs nobody and trips no rule in this system, and a likelihood-ratio test against it
still separates members from non-members at AUC ≈ 0.6–0.7. Membership is reachable from traffic
every other check is content with. That is pinned by
`test_one_ordinary_aggregate_already_discloses_who_was_in_the_cohort`.

**Ancestry follows from one reconstructed genotype.** It appears in no request, no consent form and
no answer, and falls out of the genotype anyway. It is the class easiest to miss precisely because
nothing in the request pipeline ever mentions it.

## 5. Defects found by measuring

- **Reference panel built from the people being classified.** The first version computed population
  frequencies from every donor and then classified the resolved ones — scoring a classifier on its
  own training data, which inflates the accuracy and so overstates the attack. It also modelled the
  attacker wrongly: they hold a public panel, not this cohort. Now held out, and
  `test_ancestry_is_judged_against_a_panel_of_other_people` guards it.
- **A NaN that lost quietly.** The membership panel was a fixed slice off the front of the
  non-members, which left the test set empty whenever the cohort was most of the dataset. An empty
  mean is a NaN, a NaN loses every comparison, and the analysis therefore reported *chance* instead
  of reporting that it could not run. The panel now sizes itself to what is left.
- **`Measurement`'s fifth positional field is `record_level`, not `ts`.** Passing a timestamp there
  marks a release as having handed over genotype rows outright. In a draft test this made 119 of
  120 participants look reconstructed from a single differencing pair. The same mistake was live in
  `redteam/arms.py` and had been published — see the note in
  [evaluation-arms.md](evaluation-arms.md).
- **Carrier status counted non-carriers.** The subject list included every participant
  reconstructed at a rare variant, not only those who carry one, so an unreachable finding reported
  people it did not concern.

## 6. Limits

- These are the attackers implemented here, against synthetic data. A class reported as unreachable
  **was not reached by the analysis written for it**, which is not the same as being unreachable.
  The page says this where a steward will read it, not only here.
- No external information the attacker may hold is modelled beyond what each finding's assumptions
  name. Side information is the usual way these attacks get easier.
- Confidence means something different in every class and is defined per finding. The numbers are
  not comparable across classes and must not be averaged.
- Ancestry is the attribute measured because this dataset records it. Any attribute correlated with
  genotype is reachable the same way; the others are not measured.
- The membership figure is computed against an exact answer, so it is an upper bound for a release
  that actually carried noise.
