"""Self-expiring, purpose-bound research permissions (section 7.9).

Pure Python: no database, no web and no clock of its own, so every rule is unit-testable in
isolation and evaluations can replay simulated time. `now` is passed in with every check, in epoch
seconds, exactly as the anomaly monitor takes it.

WHAT A PERMISSION IS
--------------------
A standing grant that answers "may this requester ask this *kind* of question at all, right now?".
It sits in front of the per-request machinery and does not replace any of it: consent filtering,
risk banding, the transform ladder, the privacy budget and the disclosure firewall all still run
afterwards. A permission widens nothing; it only ever narrows.

The pipeline already re-pinned the dataset and policy version at release time, which catches the
data changing under an approval. What it could not express is the other half of real research
governance:

  * an approval that **expires**. Before this module, a request approved by a steward sat in
    `approved_pending_release` indefinitely: an approval granted in March could be cashed in in
    December against an unchanged dataset. Elapsed time is itself a governance fact -- staff move
    on, ethics approvals lapse, and a decision made against last quarter's understanding should
    not execute silently a year later.
  * a **scope** that several requests draw against, rather than each request being judged only
    against itself.
  * **revocation that propagates**, so withdrawing trust reaches approvals already granted but not
    yet released, instead of only future requests.

RULE ORDER
----------
`covers()` returns `(allowed, reason_code)` and the FIRST failing rule wins, in a fixed order, so
the reason recorded in an explanation is deterministic (the same discipline as `core/consent.py`):

    1 revoked                   the permission was revoked (revocation beats everything)
    2 not_yet_valid             now < not_before
    3 expired                   now >= expires_at
    4 purpose_not_permitted     the request's purpose is outside the granted purposes
    5 disease_not_permitted     a disease-scoped grant only covers the diseases it names
    6 data_level_exceeds_scope  the grant caps granularity (boolean < count < frequency < record)
    7 cohort_out_of_scope       a cohort- or population-scoped grant only covers those
    8 dataset_version_changed   the grant is pinned to the dataset it was reviewed against
    9 policy_version_changed    ...and to the consent policy it was reviewed against
   10 epsilon_scope_exhausted   the grant's own epsilon allowance is spent

FAIL-CLOSED
-----------
`expires_at` is required: there is no such thing as a permission that never expires, because the
only safe default for an access grant is one that lapses. A grant whose scope field is `None`
means "not restricted on this axis", which is a deliberate, visible choice by the issuer rather
than an absent field.

IMMUTABILITY
------------
Nothing here mutates a permission. Revocation produces a NEW permission value with `revoked_at`
set (`revoke()`), and the store appends rather than updates, so the history of who granted and who
revoked what, and when, is reconstructable. A permission that could be quietly edited would be no
constraint at all.

HONEST LIMITS
-------------
  * A permission is an authorization record, not proof of institutional ethics approval, participant
    consent or legal authority. Issuing one asserts that a steward decided something, nothing more.
  * Expiry is wall-clock. It does not detect that the reason for a grant stopped being true before
    its expiry date.
  * The epsilon allowance here is a scope ceiling checked alongside the ledger in
    `core/transform.py`. It is not a formal differential-privacy accountant, and neither is that.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace

#: Coarse -> fine. A grant's `max_data_level` caps how fine a request may be.
DATA_LEVELS = ("boolean", "count", "frequency", "record")

REASON_TEXT = {
    "revoked": "the research permission was revoked",
    "not_yet_valid": "the research permission has not started yet",
    "expired": "the research permission has expired",
    "purpose_not_permitted": "the request purpose is outside the granted purposes",
    "disease_not_permitted": "the granted permission does not cover this disease",
    "data_level_exceeds_scope": "the request asks for finer data than the permission allows",
    "cohort_out_of_scope": "the request targets a cohort outside the granted scope",
    "dataset_version_changed": "the dataset changed since this permission was reviewed",
    "policy_version_changed": "the consent policy changed since this permission was reviewed",
    "epsilon_scope_exhausted": "the permission's privacy-budget allowance is spent",
    "no_active_permission": "no active research permission covers this request",
}


def _norm(values: Iterable[str] | None) -> frozenset[str] | None:
    """A scope axis: `None` means unrestricted, a set means restricted to exactly those values."""
    if values is None:
        return None
    return frozenset(str(v) for v in values)


@dataclass(frozen=True)
class ResearchPermission:
    """A purpose-bound grant that lapses.

    Scope fields set to `None` mean "not restricted on this axis". `expires_at` is mandatory.
    """

    permission_id: str
    requester_id: int
    issued_by: str
    issued_at: float
    expires_at: float
    purposes: frozenset[str] = frozenset()
    diseases: frozenset[str] | None = None
    max_data_level: str = "frequency"
    cohort_ids: frozenset[str] | None = None
    populations: frozenset[str] | None = None
    dataset_version: str | None = None
    policy_version: str | None = None
    max_epsilon: float | None = None
    epsilon_spent: float = 0.0
    not_before: float | None = None
    organization_id: str | None = None
    revoked_at: float | None = None
    revoked_by: str | None = None
    revocation_reason: str | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if self.max_data_level not in DATA_LEVELS:
            raise ValueError(f"unknown data level {self.max_data_level!r}")
        if self.expires_at <= self.issued_at:
            raise ValueError("a research permission must expire after it is issued")
        if not self.purposes:
            raise ValueError("a research permission must name at least one purpose")
        if self.max_epsilon is not None and self.max_epsilon < 0:
            raise ValueError("max_epsilon cannot be negative")

    # ---- state ------------------------------------------------------------------------
    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    def active_at(self, now: float) -> bool:
        return (not self.revoked
                and (self.not_before is None or now >= self.not_before)
                and now < self.expires_at)

    def seconds_remaining(self, now: float) -> float:
        return max(0.0, self.expires_at - now)

    def epsilon_remaining(self) -> float | None:
        if self.max_epsilon is None:
            return None
        return max(0.0, self.max_epsilon - self.epsilon_spent)

    # ---- immutable transitions ----------------------------------------------------------
    def revoke(self, at: float, by: str, reason: str = "") -> ResearchPermission:
        """A NEW permission value marked revoked. The original is never edited."""
        if self.revoked:
            return self
        return replace(self, revoked_at=at, revoked_by=by, revocation_reason=reason)

    def charge(self, epsilon: float) -> ResearchPermission:
        """A NEW permission value with the epsilon allowance drawn down."""
        if epsilon < 0:
            raise ValueError("cannot charge negative epsilon")
        remaining = self.epsilon_remaining()
        if remaining is not None and epsilon > remaining + 1e-12:
            raise ValueError("permission epsilon allowance exceeded")
        return replace(self, epsilon_spent=self.epsilon_spent + epsilon)

    # ---- the check --------------------------------------------------------------------
    def covers(
        self,
        request: dict,
        now: float,
        *,
        dataset_version: str | None = None,
        policy_version: str | None = None,
        epsilon: float = 0.0,
    ) -> tuple[bool, str]:
        """Whether this grant covers `request` at time `now`. First failing rule wins."""
        if self.revoked:
            return False, "revoked"
        if self.not_before is not None and now < self.not_before:
            return False, "not_yet_valid"
        if now >= self.expires_at:
            return False, "expired"

        if str(request.get("purpose")) not in self.purposes:
            return False, "purpose_not_permitted"

        disease = request.get("disease")
        if self.diseases is not None and str(disease) not in self.diseases:
            return False, "disease_not_permitted"

        level = str(request.get("data_level", "boolean"))
        if level not in DATA_LEVELS:
            return False, "data_level_exceeds_scope"
        if DATA_LEVELS.index(level) > DATA_LEVELS.index(self.max_data_level):
            return False, "data_level_exceeds_scope"

        flt = request.get("cohort_filter") or {}
        if self.cohort_ids is not None:
            asked = flt.get("cohort_id")
            # An unscoped request against a cohort-scoped grant is out of scope: the grant covers
            # named cohorts, not "everything".
            if asked is None or not _as_set(asked) <= self.cohort_ids:
                return False, "cohort_out_of_scope"
        if self.populations is not None:
            asked = flt.get("population")
            if asked is None or not _as_set(asked) <= self.populations:
                return False, "cohort_out_of_scope"

        if self.dataset_version is not None and dataset_version != self.dataset_version:
            return False, "dataset_version_changed"
        if self.policy_version is not None and policy_version != self.policy_version:
            return False, "policy_version_changed"

        remaining = self.epsilon_remaining()
        if remaining is not None and epsilon > remaining + 1e-12:
            return False, "epsilon_scope_exhausted"

        return True, "permitted"

    # ---- serialisation -----------------------------------------------------------------
    def to_json(self, now: float | None = None) -> dict:
        out = {
            "permission_id": self.permission_id,
            "requester_id": self.requester_id,
            "organization_id": self.organization_id,
            "issued_by": self.issued_by,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "not_before": self.not_before,
            "purposes": sorted(self.purposes),
            "diseases": sorted(self.diseases) if self.diseases is not None else None,
            "max_data_level": self.max_data_level,
            "cohort_ids": sorted(self.cohort_ids) if self.cohort_ids is not None else None,
            "populations": sorted(self.populations) if self.populations is not None else None,
            "dataset_version": self.dataset_version,
            "policy_version": self.policy_version,
            "max_epsilon": self.max_epsilon,
            "epsilon_spent": round(self.epsilon_spent, 6),
            "revoked_at": self.revoked_at,
            "revoked_by": self.revoked_by,
            "revocation_reason": self.revocation_reason,
            "note": self.note,
        }
        if now is not None:
            out["active"] = self.active_at(now)
            out["seconds_remaining"] = round(self.seconds_remaining(now), 3)
        return out

    @classmethod
    def from_json(cls, d: dict) -> ResearchPermission:
        return cls(
            permission_id=str(d["permission_id"]),
            requester_id=int(d["requester_id"]),
            issued_by=str(d.get("issued_by", "")),
            issued_at=float(d["issued_at"]),
            expires_at=float(d["expires_at"]),
            purposes=_norm(d.get("purposes")) or frozenset(),
            diseases=_norm(d.get("diseases")),
            max_data_level=str(d.get("max_data_level", "frequency")),
            cohort_ids=_norm(d.get("cohort_ids")),
            populations=_norm(d.get("populations")),
            dataset_version=d.get("dataset_version"),
            policy_version=d.get("policy_version"),
            max_epsilon=(None if d.get("max_epsilon") is None else float(d["max_epsilon"])),
            epsilon_spent=float(d.get("epsilon_spent", 0.0)),
            not_before=(None if d.get("not_before") is None else float(d["not_before"])),
            organization_id=d.get("organization_id"),
            revoked_at=(None if d.get("revoked_at") is None else float(d["revoked_at"])),
            revoked_by=d.get("revoked_by"),
            revocation_reason=d.get("revocation_reason"),
            note=str(d.get("note", "")),
        )


def _as_set(value) -> frozenset[str]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return frozenset(str(v) for v in value)
    return frozenset({str(value)})


def new_permission(
    permission_id: str,
    requester_id: int,
    issued_by: str,
    issued_at: float,
    ttl_seconds: float,
    purposes: Iterable[str],
    **kw,
) -> ResearchPermission:
    """Build a grant that lapses `ttl_seconds` after it is issued."""
    if ttl_seconds <= 0:
        raise ValueError("a research permission must have a positive lifetime")
    scope = dict(kw)
    for axis in ("diseases", "cohort_ids", "populations"):
        if axis in scope:
            scope[axis] = _norm(scope[axis])
    return ResearchPermission(
        permission_id=permission_id, requester_id=requester_id, issued_by=issued_by,
        issued_at=issued_at, expires_at=issued_at + ttl_seconds,
        purposes=_norm(purposes) or frozenset(), **scope)


@dataclass
class PermissionDecision:
    """Which grant authorised a request, or why none did."""

    allowed: bool
    reason: str
    permission_id: str | None = None
    seconds_remaining: float | None = None
    considered: int = 0
    per_permission: list[tuple[str, str]] = field(default_factory=list)

    @property
    def reason_text(self) -> str:
        return REASON_TEXT.get(self.reason, self.reason)

    def to_json(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "reason_text": self.reason_text,
            "permission_id": self.permission_id,
            "seconds_remaining": (None if self.seconds_remaining is None
                                  else round(self.seconds_remaining, 3)),
            "permissions_considered": self.considered,
            "per_permission": [{"permission_id": pid, "reason": r}
                               for pid, r in self.per_permission],
        }


def authorize(
    permissions: Sequence[ResearchPermission],
    request: dict,
    now: float,
    *,
    dataset_version: str | None = None,
    policy_version: str | None = None,
    epsilon: float = 0.0,
) -> PermissionDecision:
    """Find a grant that covers `request`, preferring the one that expires soonest.

    Spending the soonest-expiring applicable grant first is deliberate: it keeps longer grants in
    reserve and makes a lapse visible early, rather than letting short grants sit unused until
    they quietly expire.

    With no permission at all the answer is `no_active_permission`, never a silent allow: the
    caller decides whether permissions are required, but this function never invents one.
    """
    if not permissions:
        return PermissionDecision(False, "no_active_permission", considered=0)

    failures: list[tuple[str, str]] = []
    candidates: list[tuple[float, ResearchPermission]] = []
    for perm in permissions:
        ok, reason = perm.covers(request, now, dataset_version=dataset_version,
                                 policy_version=policy_version, epsilon=epsilon)
        if ok:
            candidates.append((perm.expires_at, perm))
        else:
            failures.append((perm.permission_id, reason))

    if not candidates:
        # Report the single most informative refusal rather than a pile: the earliest rule in the
        # documented order that any grant tripped on.
        order = list(REASON_TEXT)
        best = min(failures, key=lambda f: order.index(f[1]) if f[1] in order else len(order))
        return PermissionDecision(False, best[1], permission_id=best[0],
                                  considered=len(permissions), per_permission=failures)

    candidates.sort(key=lambda c: c[0])
    chosen = candidates[0][1]
    return PermissionDecision(
        True, "permitted", permission_id=chosen.permission_id,
        seconds_remaining=chosen.seconds_remaining(now), considered=len(permissions),
        per_permission=failures)
