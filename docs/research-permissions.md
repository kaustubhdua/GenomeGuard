# Self-expiring research permissions

Architecture record for `backend/app/core/permission.py`, its service integration and its storage.
Written to be read alongside [`cumulative-disclosure.md`](cumulative-disclosure.md).

## 1. The gap

GenomeGuard's release path was already stronger than the usual "approve once, release whenever".
`release_approved()` re-evaluates the whole request at release time: it re-pins the dataset and
consent-policy versions, re-filters consent, re-checks the credential tier and `k_min`, re-runs the
transform ladder and the anomaly monitor, and re-checks the privacy budget. Several of the things
the brief asks for under this heading therefore already existed, and are **not** claimed as new
here:

| Asked for | Status before this change |
| --- | --- |
| Dataset version restrictions | **Already present** — `priv["dataset_version"]` is pinned and re-checked at release |
| Consent withdrawal | **Already present** — withdrawal re-filters at both submit and release |
| Immutable audit history | **Already present** — hash-chained audit log |
| Scope restrictions | **Partly** — each request is scoped to itself, but nothing stood above a request |
| Expiration | **Missing** |
| Revocation propagation | **Missing** for approvals already granted |

What was missing was the dimension those re-checks cannot express: **elapsed time**.

An approval moved a request to `approved_pending_release` and left it there indefinitely. The
version pins catch the *data* changing under a decision. They cannot catch the *decision* going
stale. On an unchanged dataset, an approval granted in March could be cashed in in December and
every check would pass, because every check asks "is this still consistent with the data?" and
none asks "is this still a current decision?". Staff move on, ethics approvals lapse, and a
judgement made against last quarter's understanding should not execute silently a year later.

Two consequences followed. There was no object a steward could point at and say "this group may
ask this kind of question until this date" — only a pile of individually judged requests. And
withdrawing trust reached only future requests: revocation could not reach an approval already
granted and waiting.

## 2. What a permission is

A standing grant that **lapses**. It sits in front of the per-request machinery and replaces none
of it — consent filtering, risk banding, the transform ladder, the privacy budget and the
disclosure firewall all still run afterwards.

**A permission widens nothing; it only ever narrows.** This is the property that makes the feature
safe to add to a working system, and it is why the default configuration can enforce grants
without changing any existing behaviour (§6).

`expires_at` is mandatory. There is deliberately no such thing as a permission that never expires,
because the only safe default for an access grant is one that runs out. A scope field set to
`None` means "not restricted on this axis" — a visible choice by the issuer, not an absent field.

## 3. Rule order

`covers()` returns `(allowed, reason_code)` and the **first failing rule wins**, in a fixed order,
so the reason recorded in an explanation is deterministic. This is the same discipline as
`core/consent.py`.

| # | Reason | Checks |
| --- | --- | --- |
| 1 | `revoked` | revocation beats every other rule, including a still-live window |
| 2 | `not_yet_valid` | `now < not_before` |
| 3 | `expired` | `now >= expires_at` |
| 4 | `purpose_not_permitted` | the purpose is outside the granted purposes |
| 5 | `disease_not_permitted` | a disease-scoped grant covers only the diseases it names |
| 6 | `data_level_exceeds_scope` | `boolean < count < frequency < record` |
| 7 | `cohort_out_of_scope` | a cohort- or population-scoped grant covers only those |
| 8 | `dataset_version_changed` | pinned to the dataset it was reviewed against |
| 9 | `policy_version_changed` | pinned to the consent policy it was reviewed against |
| 10 | `epsilon_scope_exhausted` | the grant's own budget allowance is spent |

Two choices in there are worth stating because they could each have gone the other way.

**An unscoped request against a cohort-scoped grant is out of scope.** A grant naming cohort
`DIABETES-STUDY` does not cover a request with no cohort filter at all. Treating a missing filter
as "no restriction requested, therefore allowed" would make the narrowest grants the easiest to
escape.

**Revocation is checked before expiry.** A revoked grant reports `revoked`, not `expired`, even
long after its window would have closed, because why access stopped is itself the governance fact.

## 4. Choosing between grants

`authorize()` prefers the applicable grant that **expires soonest**. Spending the shortest-lived
grant first keeps longer grants in reserve and makes a lapse visible early, instead of letting
short grants sit unused until they quietly expire.

With no grant covering the request, the refusal names the single most informative reason — the
earliest rule in the table above that any grant tripped on — rather than returning a pile of
per-grant failures. The full per-grant breakdown is still carried for the steward's record.

With no permissions at all the answer is `no_active_permission`, never a silent allow. The caller
decides whether permissions are *required*; this function never invents one.

## 5. Where it runs

| Point | What happens | Why there |
| --- | --- | --- |
| `submit()`, before consent | authorize; `deny` with `research_permission_denied` | It is an authorization question and the cheapest check available, so it belongs ahead of consent, risk and the ladder |
| `review()` approve | records `reviewed_at` (already stored) | No new state: the approval's own clock is an existing immutable fact |
| `release_approved()` | `approval_expired` when the approval has outlived its TTL | Where a stale approval would otherwise be cashed in |
| `release_approved()` | re-authorize against grants **as they stand now** | Where an expiry or revocation between approval and release actually bites |
| `_release()` | charge the authorising grant's epsilon allowance | Only answered releases spend budget |
| `revoke_permission()` | sweep `approved_pending_release` | Revocation must reach approvals already granted |

Approval expiry deliberately introduced **no new column**. `reviewed_at` is already written when a
steward approves, so the approval's age is derivable from a fact the system already records and
cannot be set independently of the approval itself.

### Revocation propagation

Revoking a grant re-authorizes every one of that requester's approvals awaiting release against
what remains. An approval another live grant still covers **stands**: revoking one permission is
not a blanket stop on the requester. Those no longer covered move to `release_blocked` with reason
`research_permission_revoked`, and each is written to the audit log individually.

## 6. Configuration, and why the default is off

`GG_PERMISSIONS_REQUIRED` (default `false`) decides whether holding *no* grant is itself a refusal.
It does **not** decide whether grants are enforced:

> A requester that holds grants is held to them either way.

So issuing a permission always means something, in any configuration, and the flag only governs the
unenrolled case. This follows from §2: because a permission can only narrow, enforcing one is never
a widening of access, and there is no configuration in which a grant is silently ignored. A
deployment can therefore enrol requesters one at a time rather than switching the whole instance
over at once.

`GG_APPROVAL_TTL_SECONDS` (default 7 days) is how long an approval stays releasable. Setting it to
`0` disables approval expiry, which restores the previous indefinite behaviour; it is not
recommended and is not what any test exercises.

## 7. Immutability

Grant terms are **insert-only**, in the engine and in both stores:

* `revoke()` and `charge()` return new values; nothing mutates a `ResearchPermission` in place.
* SQLite and Postgres both keep revocations in a separate appended table rather than updating the
  grant row.
* Migration `014` revokes `UPDATE`, `DELETE` and `TRUNCATE` on `research_permissions` and
  `permission_revocations` from both runtime roles, and `CHECK (expires_at > issued_at)` enforces
  at the database level that a grant must expire.
* Issuing and revoking require `gg.admin_access`; reads stay open to the runtime, because a
  revocation the runtime could not see would not be enforced.

Consumption (`permission_epsilon`) is a ledger and **is** updated, exactly as `epsilon_ledger`
already is. The distinction is deliberate: the terms of a grant are a historical fact, how much of
it has been spent is current state.

## 8. Who may issue

Issuing and revoking are steward actions, exposed only on admin routes. A requester that could
mint, extend or renew its own grant would make the whole mechanism decorative, so there is no
requester-facing variant of any of these endpoints, and `test_only_a_steward_can_issue_or_revoke_a_permission`
pins that.

| Route | Who |
| --- | --- |
| `GET /permissions` | steward |
| `POST /permissions` | steward |
| `POST /permissions/{id}/revoke` | steward |

A refusal reason *is* shown to the requester, unlike the disclosure firewall's internals. A
requester may know that their own grant expired or does not cover a purpose: that is information
about their own authorization, not about donors or about another institution's activity.

## 9. Honest limits

* A permission is an **authorization record, not evidence**. It is not proof of institutional
  ethics approval, participant consent or legal authority. Issuing one asserts that a steward
  decided something, and nothing more. Nothing in this system verifies the decision behind it.
* **Expiry is wall-clock.** It does not detect that the reason for a grant stopped being true
  before its expiry date; it only bounds how long a stale grant can go unnoticed.
* The epsilon allowance is a **scope ceiling** checked alongside the existing ledger. Neither is a
  formal differential-privacy accountant.
* The TTL default of 7 days is a **configuration choice, not a derived safe value**. Nothing in the
  threat model says 7 days is safe and 8 is not.
* Revocation propagates to approvals awaiting release. It **cannot** recall information already
  released — no access-control mechanism can. What was answered stays answered, which is precisely
  why the disclosure firewall records it as permanent knowledge.
