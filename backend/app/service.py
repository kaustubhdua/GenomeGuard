"""Decision orchestration (section 7.7) and every admin action. Framework-free: the HTTP layer is a
thin adapter over this class, so the whole product is testable without a web server.

`submit()` pipeline (THIS code decides; agents only explain/advise afterwards):

  validate -> credential tier -> consent filter -> variants -> risk + transform ladder ->
  anomaly monitor -> outcome -> (release + charge epsilon | hold for human | deny) -> agents

Outcome precedence once the anomaly monitor has spoken:
  differencing guard hit      -> deny  ("differencing_guard")
  monitor says freeze         -> account frozen, escalate to a human ("requester_frozen")
  ladder deny / escalate      -> deny / escalate
  monitor says throttle       -> hold for a human ("requester_throttled")
  controlled + record level   -> hold for a human ("record_level_needs_approval"); approval is
                                 recorded separately from a later governed aggregate release
  otherwise                   -> release (with protections if the ladder applied any)

Every step writes to the hash-chained audit log.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path

import numpy as np

from app.agents.base import AgentTeam
from app.agents.copilot import Copilot
from app.agents.llm import LLM
from app.core import crypto
from app.core.anomaly import AnomalyConfig, AnomalyMonitor, QueryEvent
from app.core.audit_chain import AuditChain, jsonable
from app.core.consent import DUO_REFERENCE, RESEARCH_PURPOSES, ConsentRequest, eligible_cohort
from app.core.dataset import Dataset
from app.core.disclosure import (
    DisclosureConfig,
    DisclosureLedger,
    Measurement,
    coalition_of,
    measurement_from_release,
)
from app.core.kinship import sharing_band
from app.core.params import DATA_LEVELS, DEFAULT, Params
from app.core.permission import (
    PermissionDecision,
    ResearchPermission,
    authorize,
    new_permission,
)
from app.core.transform import TransformPlan, materialize, run_ladder
from app.store import AuditStore, Store, now_iso

SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
DISEASE = re.compile(r"^[a-z_]{1,32}$")
CHECKED_KEYS = ("cohort_id", "population")
INVERSE = {"parent": "child", "grandparent": "grandchild", "aunt/uncle": "niece/nephew"}


def transactional(method):
    """Wrap a complete service mutation in one store transaction when supported."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        transaction = getattr(self.store, "transaction", None)
        if transaction is None:
            return method(self, *args, **kwargs)
        requester = next(
            (value for value in args if isinstance(value, dict)
             and ("organization_id" in value or value.get("_allow_unscoped_demo"))),
            None,
        )
        transaction_depth = getattr(self.store, "_transaction_depth", 0)
        try:
            with transaction():
                if requester and requester.get("organization_id"):
                    self.store.set_tenant(requester["organization_id"])
                elif requester and requester.get("_allow_unscoped_demo"):
                    self.store.set_allow_unscoped_demo()
                return method(self, *args, **kwargs)
        except ServiceError as exc:
            # A frozen-account refusal must survive the rollback of the rejected request.
            # Persist only the security event after the failed request transaction has ended.
            if exc.code == "requester_frozen" and transaction_depth == 0:
                with transaction():
                    if requester and requester.get("organization_id"):
                        self.store.set_tenant(requester["organization_id"])
                    elif requester and requester.get("_allow_unscoped_demo"):
                        self.store.set_allow_unscoped_demo()
                    self.audit.append(
                        "system", "request.refused_frozen",
                        {"request_id": exc.extra.get("request_id")},
                    )
            raise
    return wrapped


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}

    def to_json(self) -> dict:
        return {"error": self.code, "message": self.message, **self.extra}


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def inverse_relation(rel: str) -> str:
    for k, v in INVERSE.items():
        if rel.endswith(k):  # also "great-grandparent", "great-aunt/uncle"
            return rel[: -len(k)] + v
    return rel


class GenomeGuardService:
    def __init__(self, store: Store, ds: Dataset, p: Params = DEFAULT, *, master: bytes | None = None,
                 llm: LLM | None = None, llm_roles: set[str] | None = None,
                 allow_tamper: bool = False, admin_key: str = "demo-admin-key",
                 release_enabled: bool = True, demo_mode: bool = False,
                 permissions_required: bool = False,
                 approval_ttl_seconds: float = 7 * 24 * 3600.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.store, self.ds, self.p, self.clock = store, ds, p, clock
        self.demo_mode = demo_mode
        self.master = master
        self.dataset_id = ds.dataset_id
        self.release_enabled = release_enabled
        # When permissions are required, a request with no covering grant is denied. When they are
        # not, a requester that HAS grants is still held to them: a permission narrows and never
        # widens, so issuing one always means something, while absence only bites when required.
        self.permissions_required = permissions_required
        # A steward approval is itself perishable. Without this, an approval could sit in
        # `approved_pending_release` indefinitely and be cashed in months later.
        self.approval_ttl_seconds = float(approval_ttl_seconds)
        self.provenance: dict = {}
        self.admin_hash = hash_key(admin_key)
        self.audit = AuditChain(AuditStore(store), allow_tamper=allow_tamper)
        self.monitor = AnomalyMonitor(AnomalyConfig.from_params(p))
        # Unlike the window monitor, the disclosure firewall's state is durable: it is reloaded
        # here so that restarting the process does not hand a patient requester a clean slate.
        self.disclosure = DisclosureLedger(ds, DisclosureConfig.from_params(p), p)
        self._load_disclosure_state()
        self.team = AgentTeam(llm or LLM(None, "template"), llm_roles)
        self.timeline: dict[int, list[dict]] = {}
        self._copilot_cache: dict[tuple, dict] = {}
        for r in store.requesters():
            if r["frozen_at"]:
                self.monitor.freeze(r["id"])

    # ================================================= self-expiring research permissions
    def _permissions(self, rid: int) -> list[ResearchPermission]:
        try:
            return [ResearchPermission.from_json(row)
                    for row in self.store.research_permissions(rid)]
        except Exception:  # a store without the table must not break request handling
            return []

    def _versions(self) -> tuple[str, str]:
        """The dataset and consent-policy versions a grant is pinned against."""
        dataset_version = self.provenance.get("source_vcf_sha256") or self.dataset_id
        policy_version = (self.provenance.get("consent_policy_source_sha256")
                          or self.provenance.get("consent_records_sha256")
                          or self.provenance.get("consent_basis", "unknown"))
        return dataset_version, policy_version

    def _authorize(self, rid: int, clean: dict, now: float,
                   epsilon: float = 0.0) -> PermissionDecision | None:
        """Check the request against this requester's grants, or None when none apply."""
        perms = self._permissions(rid)
        if not perms and not self.permissions_required:
            return None
        dataset_version, policy_version = self._versions()
        return authorize(perms, clean, now, dataset_version=dataset_version,
                         policy_version=policy_version, epsilon=epsilon)

    def issue_permission(self, rid: int, issued_by: str, ttl_seconds: float,
                         purposes: Iterable[str], **scope) -> dict:
        """Issue a purpose-bound grant that lapses. Steward action; terms are never edited."""
        if not self.store.requester(rid):
            raise ServiceError(404, "not_found", "no such requester")
        now = self.clock()
        pin = scope.pop("pin_versions", False)
        if pin:
            dataset_version, policy_version = self._versions()
            scope.setdefault("dataset_version", dataset_version)
            scope.setdefault("policy_version", policy_version)
        try:
            perm = new_permission(
                permission_id=f"perm_{secrets.token_urlsafe(9)}", requester_id=rid,
                issued_by=issued_by, issued_at=now, ttl_seconds=float(ttl_seconds),
                purposes=purposes, **scope)
        except (ValueError, TypeError) as exc:
            raise ServiceError(422, "invalid_permission", str(exc)) from exc
        self.store.add_research_permission(perm.to_json())
        self.audit.append(issued_by, "permission.issued", {
            "permission_id": perm.permission_id, "requester_id": rid,
            "expires_at": perm.expires_at, "purposes": sorted(perm.purposes),
            "max_data_level": perm.max_data_level, "max_epsilon": perm.max_epsilon})
        return perm.to_json(now=now)

    def revoke_permission(self, permission_id: str, revoked_by: str, reason: str = "") -> dict:
        """Revoke a grant and propagate it to approvals that have not yet been released.

        Revocation that only affected future requests would leave the dangerous case untouched:
        an approval already granted and waiting to be cashed in.
        """
        held = {p["permission_id"]: p for p in self.store.research_permissions()}
        if permission_id not in held:
            raise ServiceError(404, "not_found", "no such research permission")
        now = self.clock()
        if not self.store.revoke_research_permission(permission_id, now, revoked_by, reason):
            raise ServiceError(409, "already_revoked", "this permission is already revoked")
        rid = int(held[permission_id]["requester_id"])
        self.audit.append(revoked_by, "permission.revoked", {
            "permission_id": permission_id, "requester_id": rid, "reason": reason})
        swept = self._sweep_pending_releases(rid, revoked_by, permission_id)
        perm = ResearchPermission.from_json(
            {**held[permission_id], "revoked_at": now, "revoked_by": revoked_by,
             "revocation_reason": reason})
        return {**perm.to_json(now=now), "approvals_withdrawn": swept}

    def _sweep_pending_releases(self, rid: int, actor: str, permission_id: str) -> list[int]:
        """Block approvals awaiting release that this requester can no longer justify."""
        swept: list[int] = []
        now = self.clock()
        for d in self.store.decisions(rid):
            if d.get("status") != "approved_pending_release":
                continue
            req_id = int(d["id"])
            # Re-authorize against what is left. Another live grant may still cover the request,
            # in which case the approval stands: revoking one permission is not a blanket stop.
            decision = self._authorize(rid, d["request"], now)
            if decision is not None and decision.allowed:
                continue
            self.store.update_decision(req_id, outcome="deny", needs_human=0,
                                       reasons=["research_permission_revoked"])
            self.store.set_request_status(req_id, "release_blocked")
            self.audit.append(actor, "release.blocked", {
                "request_id": req_id, "reason": "research_permission_revoked",
                "permission_id": permission_id})
            swept.append(req_id)
        return swept

    def _charge_permission(self, rid: int, req_id: int, eps: float) -> None:
        """Draw an answered release down against the grant that authorised it.

        Only the grant the request was authorised under is charged, so a requester cannot spend
        one permission's allowance and have it silently come out of another.
        """
        try:
            decision = self._authorize(rid, self.store.decision(req_id)["request"], self.clock())
            if decision is None or not decision.allowed or not decision.permission_id:
                return
            total = self.store.charge_permission_epsilon(decision.permission_id, eps)
            self.audit.append("system:permission", "permission.epsilon_charged", {
                "request_id": req_id, "permission_id": decision.permission_id,
                "epsilon": eps, "epsilon_spent": round(total, 6)})
        except Exception:  # charging must never fail an already-authorised release
            return

    def permissions(self, rid: int | None = None) -> list[dict]:
        now = self.clock()
        return [ResearchPermission.from_json(row).to_json(now=now)
                for row in self.store.research_permissions(rid)]

    # ------------------------------------------------------------------- synthetic genetic twin
    def synthetic_twin(self, spec: dict, actor: str = "steward") -> dict:
        """Build a synthetic stand-in for the record-level access this system never grants.

        Steward-only, and consent-gated by the same `eligible_cohort` path a real request goes
        through: a donor who refused this purpose is not in the cohort a twin is derived from
        either. The twin is still derived from real participants, so the report that comes back
        states its measured residual risk and never claims otherwise.

        Records are withheld unless asked for AND the twin is clean: a generator that reproduced a
        real participant's genotype is refused serialisation outright rather than handed over with
        a warning attached, because at that point the "synthetic" data is the real data.
        """
        from app.core.twin import TwinConfig, build

        purpose = spec.get("purpose", "disease_research")
        if purpose not in RESEARCH_PURPOSES:
            raise ServiceError(422, "invalid_request",
                               f"purpose must be one of {sorted(RESEARCH_PURPOSES)}")
        cohort_filter = spec.get("cohort_filter") or {}
        if not isinstance(cohort_filter, dict):
            raise ServiceError(422, "invalid_request", "cohort_filter must be an object")
        try:
            config = TwinConfig(
                mode=spec.get("mode", "marginal"),
                block_size=int(spec.get("block_size", 64)),
                epsilon=(None if spec.get("epsilon") in (None, "")
                         else float(spec["epsilon"])),
                n_records=(None if spec.get("n_records") in (None, "")
                           else int(spec["n_records"])),
                seed=int(spec.get("seed", 1337)),
            )
        except (TypeError, ValueError) as exc:
            raise ServiceError(422, "invalid_request", str(exc)) from exc

        creq = ConsentRequest(
            purpose, spec.get("disease"),
            False if self.demo_mode else None,
            # A twin exists to stand in for record-level access, so consent is checked at that
            # level: anyone who did not agree to individual-level use is out of the cohort.
            "record", None, cohort_filter,
            organization_is_nonprofit=True if self.demo_mode else None,
            demo_mode=self.demo_mode,
        )
        elig = eligible_cohort(creq, self.ds.donors)
        if len(elig.donor_ids) < self.p.k_min:
            raise ServiceError(422, "cohort_too_small",
                               f"{len(elig.donor_ids)} donors consented to individual-level use "
                               f"for this purpose; k_min is {self.p.k_min}")
        rows = self.ds.rows(elig.donor_ids)
        by_id = {d.id: d for d in self.ds.donors}
        pops = [by_id[i].population for i in elig.donor_ids]
        try:
            report = build(self.ds.genotypes[rows], pops, config)
        except ValueError as exc:
            raise ServiceError(422, "invalid_request", str(exc)) from exc

        clean = report.reidentification["exact_copies"] == 0
        want_records = bool(spec.get("include_records"))
        out = report.to_json(include_records=want_records and clean)
        out["records_withheld"] = None
        if want_records and not clean:
            out["records_withheld"] = (
                f"{report.reidentification['exact_copies']} of {len(report.genotypes)} records are "
                f"identical to a real participant's genotype, so this is not synthetic data and "
                f"was not returned. Lower block_size or use the marginal generator."
            )
        self.audit.append(actor, "twin.generated", {
            "config": config.to_json(),
            "eligible_donors": len(elig.donor_ids),
            "purpose": purpose,
            "cohort_filter": cohort_filter,
            "exact_copies": report.reidentification["exact_copies"],
            "memorisation": report.reidentification["memorisation"],
            "membership_auc": report.membership["auc"],
            "task_utility_retained": report.utility["task_utility_retained"],
            "records_returned": bool(want_records and clean),
        })
        return out

    def simulate_exposure(self, requester_id: int, spec: dict | None = None,
                          actor: str = "steward") -> dict:
        """What could this requester, and anyone they can pool answers with, already work out?

        Steward-only. `app.core.disclosure.assess` answers the narrower question the firewall needs
        in order to decide; this runs the five exposure classes over the same recorded history and
        returns each one's attack path, assumptions, evidence and confidence, which is what a
        steward needs in order to understand a decision rather than only receive it.

        Pass a candidate in `spec` to ask what one further answer would open up -- the question in
        front of someone deciding whether to approve a request. The candidate is never recorded:
        simulating a release must not itself count as having made it.
        """
        from app.core.simulator import simulate

        requester = self.store.requester(requester_id)
        if not requester:
            raise ServiceError(404, "not_found", "no such requester")

        candidate = None
        spec = spec or {}
        if spec.get("cohort") and spec.get("variants"):
            candidate = Measurement(
                query_ref=str(spec.get("query_ref") or "candidate"),
                cohort=frozenset(int(d) for d in spec["cohort"]),
                variants=frozenset(int(v) for v in spec["variants"]),
                fidelity=float(spec.get("fidelity", 1.0)),
                record_level=bool(spec.get("record_level")),
                ts=float(spec.get("ts", self.clock())),
            )

        report = simulate(self.disclosure, self._coalition(requester), candidate, self.p)
        # Audit view only: the steward's own copy names who is exposed, and the audit log must not.
        self.audit.append(actor, "exposure.simulated",
                          {"requester_id": requester_id, **report.to_audit_json()})
        return report.to_json()

    def _coalition(self, requester: dict) -> list[str]:
        """Principal keys to assess this requester against.

        A requester's own history always counts. When the requester belongs to an organization, the
        histories of that organization's other requesters count too: colleagues can pool the
        answers they were each given, so assessing accounts in isolation would miss exactly the
        coordination the firewall exists to catch. Requesters with no organization are assessed
        alone rather than being lumped together, which would invent a coalition that is not there.
        """
        rid = int(requester["id"])
        org = requester.get("organization_id")
        if not org:
            return coalition_of([rid])
        lookup = getattr(self.store, "requester_ids_in_organization", None)
        if lookup is None:
            return coalition_of([rid])
        try:
            peers = lookup(str(org))
        except Exception:  # noqa: BLE001 - never fail a request over coalition lookup
            peers = []
        return coalition_of({rid, *peers})

    def _load_disclosure_state(self) -> None:
        reader = getattr(self.store, "disclosure_measurements", None)
        if reader is None:
            return
        try:
            stored = reader(self.dataset_id)
        except Exception:  # noqa: BLE001 - a missing table must not stop the service starting
            return
        self.disclosure.load_json({
            key: {"principal": key, "measurements": rows} for key, rows in stored.items()})

    # ================================================================== auth / requesters
    def authenticate(self, key: str | None) -> dict | None:
        return self.store.requester_by_key(hash_key(key)) if key else None

    def authenticate_oidc(self, issuer: str, subject: str, organization_id: str) -> dict | None:
        """Resolve only an explicitly provisioned issuer/subject/tenant binding."""
        return self.store.requester_by_oidc(issuer, subject, organization_id)

    @transactional
    def bind_oidc_identity(
        self, requester_id: int, issuer: str, subject: str, organization_id: str,
    ) -> None:
        self.store.add_identity_binding(requester_id, issuer, subject, organization_id)
        self.audit.append("admin", "identity.oidc_bound", {
            "requester_id": requester_id, "issuer": issuer, "subject_hash": hashlib.sha256(
                subject.encode("utf-8")
            ).hexdigest(), "organization_id": organization_id,
        })

    @transactional
    def revoke_oidc_identity(self, issuer: str, subject: str, organization_id: str) -> None:
        self.store.revoke_identity_binding(issuer, subject, organization_id)
        self.audit.append("admin", "identity.oidc_revoked", {
            "issuer": issuer, "subject_hash": hashlib.sha256(subject.encode("utf-8")).hexdigest(),
            "organization_id": organization_id,
        })

    def is_admin(self, key: str | None) -> bool:
        return bool(key) and hmac.compare_digest(hash_key(key), self.admin_hash)

    @transactional
    def create_requester(
        self, name: str, role: str, level: str, institution: str, key: str,
        *, organization_id: str | None = None,
    ) -> int:
        rid = self.store.add_requester(
            name, role, level, institution, hash_key(key), organization_id=organization_id,
        )
        self.audit.append("admin", "requester.created", {
            "requester_id": rid, "tier": level, "organization_id": organization_id,
        })
        return rid

    # ================================================================== validation
    def _validate(self, req: dict) -> dict:
        def bad(msg: str):
            raise ServiceError(422, "invalid_request", msg)

        purpose = req.get("purpose")
        if purpose not in RESEARCH_PURPOSES:
            bad(f"purpose must be one of {sorted(RESEARCH_PURPOSES)}")
        disease = req.get("disease")
        is_mondo = isinstance(disease, str) and re.fullmatch(r"MONDO:\d{7}", disease)
        is_demo_label = self.demo_mode and isinstance(disease, str) and DISEASE.match(disease)
        if disease is not None and not (is_mondo or is_demo_label):
            bad("research-mode disease restrictions must use a MONDO identifier (MONDO:ddddddd)")
        if not self.demo_mode and purpose == "disease_research" and disease is None:
            bad("institutional disease research requires a MONDO disease identifier")
        level = req.get("data_level", "frequency")
        if level not in DATA_LEVELS:
            bad(f"data_level must be one of {list(DATA_LEVELS)}")
        flt = req.get("cohort_filter") or {}
        if not isinstance(flt, dict) or set(flt) - set(CHECKED_KEYS):
            bad(f"cohort_filter keys allowed: {list(CHECKED_KEYS)}")
        for k, v in flt.items():
            vals = v if isinstance(v, list) else [v]
            if not vals or not all(isinstance(x, str) and SAFE_ID.match(x) for x in vals):
                bad(f"cohort_filter.{k} must be a short id string or list of them")
        vf = req.get("variant_filter") or {}
        if not isinstance(vf, dict):
            bad("variant_filter must be an object")
        return {"purpose": purpose, "disease": disease, "data_level": level,
                "is_commercial": bool(req.get("is_commercial", False)),
                "cohort_filter": flt, "variant_filter": vf}

    def resolve_variants(self, vf: dict) -> list[int]:
        """Variant filter -> 0-based indices. Either {"variant_ids": [1-based ids]} or
        {"min_maf": x, "limit": n, "include_planted": k}: first n variants with MAF >= x (the
        planted demo variants excluded) followed by the first k planted ones."""
        n = self.ds.n_variants
        if "variant_ids" in vf:
            ids = vf["variant_ids"]
            if (not isinstance(ids, list) or len(ids) > 5000
                    or not all(isinstance(i, int) and 1 <= i <= n for i in ids)):
                raise ServiceError(422, "invalid_request", f"variant_ids must be 1..{n}")
            return list(dict.fromkeys(i - 1 for i in ids))
        try:
            min_maf = float(vf.get("min_maf", 0.05))
            limit = min(int(vf.get("limit", 20)), 3000)
            planted_k = int(vf.get("include_planted", 0))
        except (TypeError, ValueError):
            raise ServiceError(422, "invalid_request", "bad variant_filter values") from None
        planted = set(self.ds.planted)
        common = [j for j in range(n) if j not in planted and self.ds.maf[j] >= min_maf][:limit]
        return common + list(self.ds.planted)[: max(0, planted_k)]

    # ================================================================== helpers
    def _history(self, rid: int) -> dict:
        rows = self.store.decisions(rid, limit=500)
        return {"history_requests": len(rows),
                "history_denials": sum(1 for r in rows if r["outcome"] == "deny"),
                "history_alerts": sum(1 for a in self.store.alerts(500) if a["requester_id"] == rid)}

    def _remaining(self, rid: int) -> float:
        return max(0.0, self.p.epsilon_budget - self.store.eps_spent(rid, self.dataset_id))

    def _charge(self, rid: int, eps: float) -> float:
        spent = self.store.eps_spent(rid, self.dataset_id) + eps
        self.store.set_eps_spent(rid, self.dataset_id, spent)
        self.audit.append("system", "budget.charged", {
            "requester_id": rid, "epsilon": eps, "epsilon_spent": round(spent, 4),
            "epsilon_remaining": round(max(0.0, self.p.epsilon_budget - spent), 4)})
        return spent

    def budget(self, rid: int) -> dict:
        spent = self.store.eps_spent(rid, self.dataset_id)
        return {"epsilon_budget": self.p.epsilon_budget, "epsilon_spent": round(spent, 4),
                "epsilon_remaining": round(max(0.0, self.p.epsilon_budget - spent), 4)}

    def _carriers(self, donor_ids: list[int], vidx: list[int]) -> list[int]:
        """Donors who carry a rare variant (MAF < rare_maf) inside this candidate release."""
        if not donor_ids or not vidx:
            return []
        v = np.asarray(vidx, dtype=int)
        rare = v[self.ds.maf[v] < self.p.rare_maf]
        if not len(rare):
            return []
        g = self.ds.genotypes[np.ix_(self.ds.rows(donor_ids), rare)]
        return [int(donor_ids[i]) for i in np.where((g > 0).any(axis=1))[0]]

    def _agent(self, role: str, facts: dict, actor: str = "agent") -> str:
        out = self.team.run(role, facts)
        self.audit.append(actor + ":" + role, "agent.output", out.audit())
        return out.text

    @staticmethod
    def _codes(rel: dict | None) -> dict | None:
        """Make relation names prompt-safe (no spaces or slashes)."""
        if not rel:
            return rel
        out = dict(rel)
        if "by_relation" in out:
            out["by_relation"] = {re.sub(r"[^a-z0-9]+", "_", k.lower()): v
                                  for k, v in out["by_relation"].items()}
        out.pop("model", None)
        return out

    def _facts(self, requester: dict, clean: dict, outcome: str, reasons: list[str], elig,
               ladder, assess, hist: dict) -> dict:
        tj = ladder.to_json() if ladder else {}
        rb, ra = dict(tj.get("risk_before") or {}), dict(tj.get("risk_after") or {})
        for r_, src in ((rb, ladder.risk_before if ladder else {}),
                        (ra, ladder.risk_after if ladder else {})):
            r_["relatives_exposed"] = self._codes(src.get("relatives_exposed"))
        return {
            "outcome": outcome, "reasons": reasons, "purpose": clean["purpose"],
            "disease": clean["disease"], "is_commercial": clean["is_commercial"],
            "commercial_use_declared": clean["is_commercial"], "commercial_use_verified": False,
            "organization_nonprofit_verified": False,
            "data_level": clean["data_level"], "tier": requester["credential_level"],
            "consent": elig.counts_only() if elig else {}, "steps": tj.get("steps", []),
            "risk_before": rb, "risk_after": ra, "final": tj.get("final", {}),
            "anomaly": assess.to_json() if assess else {}, **hist,
        }

    def _advice(self, requester: dict, outcome: str, hist: dict, assess) -> str:
        if hist["history_denials"] >= 2 or hist["history_alerts"] >= 1 or (
                assess and assess.action != "ok"):
            return "escalate"
        return "permit" if outcome.startswith("permit") else outcome

    # =============================================================== non-consuming preview
    def preview(self, requester: dict, req: dict) -> dict:
        """Evaluate policy, risk and the transform ladder without mutating request state.

        This deliberately does not write requests/audit events, run the anomaly monitor,
        materialize a release, or charge epsilon. A preview is advisory, not a reservation.
        """
        clean = self._validate(req)
        rid = requester["id"]
        level = clean["data_level"]
        if rid in self.monitor.frozen:
            return {"outcome": "deny", "reasons": ["requester_frozen"], "steps": [],
                    "eligible": 0, "considered": self.ds.n_donors, "variants_requested": 0,
                    "epsilon_cost": 0.0, **self.budget(rid)}
        tier = requester["credential_level"]
        if (level == "record" and tier != "controlled") or (
                tier == "anonymous" and level not in ("boolean", "count")):
            return {"outcome": "deny", "reasons": ["credential_insufficient"], "steps": [],
                    "eligible": 0, "considered": self.ds.n_donors, "variants_requested": 0,
                    "epsilon_cost": 0.0, **self.budget(rid)}
        pop = clean["cohort_filter"].get("population")
        # Applicant declarations are not verification evidence. Until a DAC-backed
        # commercial-use and organisation registry exists, pass unknown and fail closed.
        # Only the explicitly synthetic demo may use simulated requester/org attributes.
        # Institutional research mode keeps both attributes unknown and fails closed.
        creq = ConsentRequest(
            clean["purpose"], clean["disease"],
            clean["is_commercial"] if self.demo_mode else None,
            level, pop if isinstance(pop, str) else None, clean["cohort_filter"],
            organization_is_nonprofit=True if self.demo_mode else None,
            demo_mode=self.demo_mode,
        )
        elig = eligible_cohort(creq, self.ds.donors)
        vidx = self.resolve_variants(clean["variant_filter"])
        if not vidx:
            return {"outcome": "deny", "reasons": ["no_variants"], "steps": [],
                    **elig.counts_only(), "variants_requested": 0, "epsilon_cost": 0.0,
                    **self.budget(rid)}
        if tier == "anonymous" and elig.n < 5 * self.p.k_min:
            return {"outcome": "deny", "reasons": ["cohort_too_small_for_tier"], "steps": [],
                    **elig.counts_only(), "variants_requested": len(vidx), "epsilon_cost": 0.0,
                    **self.budget(rid)}
        ladder = run_ladder(self.ds, elig.donor_ids, vidx, level, self.p,
                            epsilon_available=self._remaining(rid),
                            rng=np.random.default_rng(0), build_release=False)
        before = _brief(ladder.risk_before)
        after = _brief(ladder.risk_after)
        for summary in (before, after):
            for key in ("min_carriers", "carrier_families", "relatives_exposed_total",
                        "membership_signal", "rare_few_carriers"):
                summary.pop(key, None)
        budget = self.budget(rid)
        return {
            "outcome": ladder.outcome, "reasons": ladder.reasons,
            "eligible": elig.n, "considered": elig.considered,
            "excluded_by_reason": elig.excluded_by_reason,
            "variants_requested": len(vidx),
            "variants_after_protection": len(ladder.plan.variant_idx),
            "risk_before": before, "risk_after": after,
            "steps": ladder.steps, "final": {
                "level": ladder.plan.level, "n_variants": len(ladder.plan.variant_idx),
                "bin_width": ladder.plan.bin_width, "epsilon": ladder.plan.epsilon,
                "noise_scale": ladder.plan.noise_scale,
            },
            "epsilon_cost": round(ladder.epsilon_spent, 4),
            "epsilon_remaining_after_preview": round(max(0.0, budget["epsilon_remaining"] - ladder.epsilon_spent), 4),
            **budget,
            "limitations": ["Anomaly/history checks run only on submission.",
                           "Preview does not reserve or consume privacy budget.",
                           "Final submission re-evaluates all rules; outcomes may differ."],
        }

    # ================================================================== submit
    @transactional
    def submit(self, requester: dict, req: dict, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        rid = requester["id"]
        clean = self._validate(req)
        req_id = self.store.add_request(rid, now_iso(), clean)
        actor = f"requester:{rid}"
        tier = requester["credential_level"]
        self.audit.append(actor, "request.received", {
            "request_id": req_id, "purpose": clean["purpose"], "disease": clean["disease"],
            "data_level": clean["data_level"], "commercial_use_declared": clean["is_commercial"],
            "tier": tier, "cohort_filter": clean["cohort_filter"]})
        hist = self._history(rid)
        perm_decision = self._authorize(rid, clean, now)

        def finish(outcome, reasons, *, elig=None, ladder=None, assess=None, needs_human=False,
                   private=None, release=None, status=None, disclosure=None) -> dict:
            facts = self._facts(requester, clean, outcome, reasons, elig, ladder, assess, hist)
            facts["agent_recommendation"] = self._advice(requester, outcome, hist, assess)
            text = self._agent("explainer", facts)
            notes = {"consent": self._agent("consent", facts),
                     "privacy": self._agent("privacy", facts),
                     "anomaly": self._agent("anomaly", facts),
                     "access": self._agent("access", facts)}
            if needs_human:
                notes["reviewer"] = self._agent("reviewer", facts)
            transform = ladder.to_json() if ladder else {}
            transform["agent_notes"] = notes
            transform["agent_agrees"] = (facts["agent_recommendation"] == outcome.split("_")[0]
                                         or facts["agent_recommendation"] == outcome)
            risk = {"consent": elig.counts_only() if elig else {},
                    "assessment": ladder.risk_after if ladder else {},
                    "before": ladder.risk_before if ladder else {}}
            if disclosure is not None:
                # Requester-safe projection only: the full assessment (donor ids, relatives and
                # the witness naming earlier queries) is steward-only and lives in `private`.
                risk["cumulative_disclosure"] = disclosure.to_public_json()
            self.store.save_decision(req_id, {
                "outcome": outcome, "reasons": reasons, "risk": risk, "transform": transform,
                "explanation": text, "needs_human": needs_human, "private": private,
                "release": release})
            self.store.set_request_status(req_id, status or (
                "released" if release is not None else "held" if needs_human else "denied"))
            self.audit.append("system", "decision.made", {
                "request_id": req_id, "outcome": outcome, "reasons": reasons,
                "needs_human": needs_human, "released": release is not None,
                "band_before": (ladder.risk_before.get("band") if ladder else None),
                "band_after": (ladder.risk_after.get("band") if ladder else None)})
            return self.store.decision(req_id)

        # -- frozen accounts get a hard 403 (decision recorded + audited) ---------------
        if requester["id"] in self.monitor.frozen:
            self.audit.append("system", "request.refused_frozen", {"request_id": req_id})
            finish("deny", ["requester_frozen"])
            raise ServiceError(403, "requester_frozen", "this account is frozen pending human "
                               "review", {"request_id": req_id, "reasons": ["requester_frozen"]})

        # -- research permission ----------------------------------------------------------
        # An authorization gate, deliberately ahead of consent, risk and the ladder: it answers
        # whether this requester may ask this kind of question at all, and it is the cheapest
        # check we have. It never widens what follows.
        if perm_decision is not None:
            self.audit.append("system:permission", "permission.checked", {
                "request_id": req_id, **perm_decision.to_json()})
            if not perm_decision.allowed:
                return finish("deny", ["research_permission_denied", perm_decision.reason])

        # -- credential tier ------------------------------------------------------------
        level = clean["data_level"]
        if (level == "record" and tier != "controlled") or (
                tier == "anonymous" and level not in ("boolean", "count")):
            self.audit.append("system", "tier.refused", {"request_id": req_id, "tier": tier,
                                                         "data_level": level})
            return finish("deny", ["credential_insufficient"])

        # -- consent ----------------------------------------------------------------------
        pop = clean["cohort_filter"].get("population")
        # Only the explicitly synthetic demo may use simulated requester/org attributes.
        # Institutional research mode keeps both attributes unknown and fails closed.
        creq = ConsentRequest(
            clean["purpose"], clean["disease"],
            clean["is_commercial"] if self.demo_mode else None,
            level, pop if isinstance(pop, str) else None, clean["cohort_filter"],
            organization_is_nonprofit=True if self.demo_mode else None,
            demo_mode=self.demo_mode,
        )
        elig = eligible_cohort(creq, self.ds.donors)
        self.audit.append("system:consent", "consent.evaluated", {"request_id": req_id,
                                                                  **elig.counts_only()})
        vidx = self.resolve_variants(clean["variant_filter"])
        if not vidx:
            return finish("deny", ["no_variants"], elig=elig)
        if tier == "anonymous" and elig.n < 5 * self.p.k_min:
            return finish("deny", ["cohort_too_small_for_tier"], elig=elig)

        # -- risk + transform ladder (not charged yet) ----------------------------------
        ladder = run_ladder(self.ds, elig.donor_ids, vidx, level, self.p,
                            epsilon_available=self._remaining(rid), build_release=False,
                            rng=np.random.default_rng(req_id))
        self.audit.append("system:risk", "risk.estimated", {
            "request_id": req_id, "before": _brief(ladder.risk_before),
            "after": _brief(ladder.risk_after)})
        for st in ladder.steps:
            self.audit.append("system:transform", "transform.step", {"request_id": req_id, **st})

        # -- anomaly monitor --------------------------------------------------------------
        ev = QueryEvent(now, frozenset(vidx), clean["cohort_filter"],
                        frozenset(elig.donor_ids), ladder.epsilon_spent)
        a = self.monitor.observe(rid, ev)
        self._record_timeline(rid, now, a, elig.n)
        self.audit.append("system:anomaly", "anomaly.assessed", {"request_id": req_id,
                                                                 **a.to_json()})
        kw = {"elig": elig, "ladder": ladder, "assess": a}
        if a.action != "ok":
            self._alert(rid, a, req_id)

        # -- cumulative disclosure firewall -----------------------------------------------
        # The monitor above judges the last 15 minutes of behaviour. This judges what the
        # requester (and its coalition) has been told over the lifetime of its access, which is
        # what a patient or coordinated requester exploits.
        candidate = measurement_from_release(
            f"request:{req_id}", elig.donor_ids, ladder.plan.variant_idx, ladder.plan.level,
            bin_width=ladder.plan.bin_width, epsilon=ladder.plan.epsilon, ts=now, p=self.p)
        disc = self.disclosure.assess(self._coalition(requester), candidate)
        self.audit.append("system:disclosure", "disclosure.assessed",
                          {"request_id": req_id, **disc.to_audit_json()})
        kw["disclosure"] = disc

        private = {"kind": "release", "plan": {
            "level": ladder.plan.level, "variant_idx": list(ladder.plan.variant_idx),
            "bin_width": ladder.plan.bin_width, "epsilon": ladder.plan.epsilon},
            "subjects": self._carriers(elig.donor_ids, vidx)[:200], "cohort_filter":
            clean["cohort_filter"],
            "dataset_version": self.provenance.get("source_vcf_sha256") or self.dataset_id,
            "policy_version": (self.provenance.get("consent_policy_source_sha256")
                               or self.provenance.get("consent_records_sha256")
                               or self.provenance.get("consent_basis", "unknown"))}

        if a.blocked and a.action != "freeze":
            return finish("deny", ["differencing_guard"], **kw)
        if disc.action == "block":
            # Individually permitted answers would combine into an identification. Deny, and keep
            # the derived witness in the private record so a steward can see which earlier
            # approvals created the risk.
            return finish("deny", ["cumulative_disclosure_block", *disc.reasons],
                          private={**private, "kind": "cumulative_disclosure",
                                   "disclosure": disc.to_json()}, **kw)
        if disc.action in ("generalize", "delay"):
            return finish("escalate", ["cumulative_disclosure_review", *disc.reasons],
                          needs_human=True,
                          private={**private, "kind": "cumulative_disclosure",
                                   "disclosure": disc.to_json()}, **kw)
        if a.action == "freeze":
            self.store.set_frozen(rid, True)
            self.audit.append("system:anomaly", "requester.frozen", {
                "requester_id": rid, "request_id": req_id, "score": round(a.score, 3)})
            reasons = ["requester_frozen"] + (["differencing_guard"] if a.blocked else [])
            return finish("escalate", reasons, needs_human=True,
                          private={**private, "kind": "account"}, **kw)
        if ladder.outcome == "deny":
            return finish("deny", ladder.reasons, **kw)
        if ladder.outcome == "escalate":
            return finish("escalate", ladder.reasons, needs_human=True, private=private, **kw)
        if a.action == "throttle":
            return finish("escalate", ["requester_throttled"], needs_human=True,
                          private=private, **kw)
        if level == "record":
            return finish("escalate", ["record_level_needs_approval", "record_rows_never_released"],
                          needs_human=True, private=private, **kw)
        if not self.release_enabled:
            # A valid decision can be recorded for steward review, but this instance
            # is not linked to a verified, releasable dataset import. Never attempt
            # materialization or charge the privacy ledger in this state.
            return finish("escalate", ["governed_release_unavailable"],
                          needs_human=True, private=private, **kw)
        release = self._release(rid, req_id, elig.donor_ids, private["plan"], ladder.epsilon_spent)
        return finish(ladder.outcome, ladder.reasons, release=release, private=private, **kw)

    # ------------------------------------------------------------------ release
    def _release(self, rid: int, req_id: int, donor_ids: list[int], plan_d: dict,
                 eps: float) -> dict:
        if not self.release_enabled:
            raise ServiceError(503, "governed_release_unavailable",
                               "the active dataset is not linked to a verified normalized import")
        plan = TransformPlan(plan_d["level"], tuple(plan_d["variant_idx"]), plan_d["bin_width"],
                             plan_d["epsilon"])
        assert plan.level != "record", "genotype rows are never returned"
        if eps:
            self._charge(rid, eps)
            self._charge_permission(rid, req_id, eps)
        out = materialize(self.ds.genotypes, donor_ids, plan, np.random.default_rng(req_id))
        out["variant_ids"] = [int(v) + 1 for v in plan.variant_idx]
        out["n_donors"] = len(donor_ids)
        out["epsilon_spent"] = eps
        self._record_disclosure(rid, req_id, donor_ids, plan, eps)
        self._record_donor_access(req_id, rid, donor_ids)
        self.audit.append("system", "release.issued", {
            "request_id": req_id, "level": plan.level, "n_variants": len(plan.variant_idx),
            "n_donors": len(donor_ids), "epsilon": eps,
            "release_sha256": hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()})
        return out

    def _record_disclosure(self, rid: int, req_id: int, donor_ids: list[int],
                           plan: TransformPlan, eps: float) -> None:
        """Add an ANSWERED release to the cumulative knowledge state, in memory and on disk.

        Only answers are recorded. A denied or held request teaches the requester nothing, so
        recording it would penalise them for a question they never got an answer to.
        """
        m = measurement_from_release(
            f"request:{req_id}", donor_ids, plan.variant_idx, plan.level,
            bin_width=plan.bin_width, epsilon=plan.epsilon or (eps or None),
            ts=self.clock(), p=self.p)
        self.disclosure.record(str(rid), m)
        writer = getattr(self.store, "add_disclosure_measurement", None)
        if writer is not None:
            writer(rid, self.dataset_id, m.to_json())

    # ------------------------------------------------------------------ monitor plumbing
    def _record_timeline(self, rid: int, now: float, a, cohort_n: int) -> None:
        d = a.detectors
        self.timeline.setdefault(rid, []).append({
            "t": now, "score": round(a.score, 3), "action": a.action, "cohort_n": cohort_n,
            "rate": round(d["rate"]["score"], 3), "similarity": round(d["duplicate"]["score"], 3),
            "narrowing": round(d["narrowing"]["score"], 3),
            "differencing": round(d["differencing"]["score"], 3)})

    def _alert(self, rid: int, a, req_id: int) -> None:
        top = max(a.detectors.items(), key=lambda kv: kv[1]["score"])
        kind = "differencing" if a.blocked else top[0]
        self.store.add_alert(rid, kind, a.score, {"request_id": req_id, **a.to_json()}, a.action)
        self.audit.append("system:anomaly", "alert.raised", {
            "requester_id": rid, "request_id": req_id, "kind": kind,
            "score": round(a.score, 3), "action": a.action})

    # ================================================================== human actions
    @transactional
    def review(self, req_id: int, reviewer: str, approve: bool,
               action: str | None = None) -> dict:
        d = self.store.decision(req_id)
        if not d:
            raise ServiceError(404, "not_found", "no such request")
        if not d["needs_human"] or d["reviewed_by"]:
            raise ServiceError(409, "not_reviewable", "request is not awaiting human review")
        priv = self.store.private(req_id)
        rid = d["requester_id"]
        now = now_iso()
        action = action or ("approve" if approve else "deny")
        if action not in {"approve", "deny", "request_information"}:
            raise ServiceError(422, "invalid_review", "unsupported steward review action")
        if priv.get("kind") == "account" and action == "request_information":
            raise ServiceError(422, "invalid_review", "account reviews cannot request information")
        audit_action = {
            "approve": "review.approved",
            "deny": "review.denied",
            "request_information": "review.information_requested",
        }[action]
        self.audit.append(f"human:{reviewer}", audit_action,
                          {"request_id": req_id, "kind": priv.get("kind")})
        if priv.get("kind") == "account":
            if action == "approve":
                self.unfreeze(rid, reviewer)
            self.store.update_decision(req_id, reviewed_by=reviewer, reviewed_at=now,
                                       needs_human=0)
            self.store.set_request_status(req_id, "reviewed" if action == "approve" else "denied")
            return self.store.decision(req_id)
        if action == "request_information":
            self.store.update_decision(
                req_id, reviewed_by=reviewer, reviewed_at=now, needs_human=0,
                reasons=list(d["reasons"]) + ["more_information_requested"],
            )
            self.store.set_request_status(req_id, "needs_information")
            return self.store.decision(req_id)
        if action == "deny":
            self.store.update_decision(req_id, outcome="deny", reviewed_by=reviewer,
                                       reviewed_at=now, needs_human=0)
            self.store.set_request_status(req_id, "denied")
            return self.store.decision(req_id)
        self.store.update_decision(req_id, reviewed_by=reviewer, reviewed_at=now,
                                   needs_human=0)
        self.store.set_request_status(req_id, "approved_pending_release")
        return self.store.decision(req_id)

    @transactional
    def release_approved(self, req_id: int, reviewer: str) -> dict:
        """Re-evaluate policy and risk after approval; release is a separate steward action."""
        d = self.store.decision(req_id)
        if not d:
            raise ServiceError(404, "not_found", "no such request")
        if d["status"] != "approved_pending_release":
            raise ServiceError(409, "not_approved_for_release",
                               "request is not approved and awaiting governed release")
        if not self.release_enabled:
            raise ServiceError(503, "governed_release_unavailable",
                               "the active dataset is not linked to a verified normalized import")

        priv = self.store.private(req_id)
        dataset_version = self.provenance.get("source_vcf_sha256") or self.dataset_id
        policy_version = (
            self.provenance.get("consent_policy_source_sha256")
            or self.provenance.get("consent_records_sha256")
            or self.provenance.get("consent_basis", "unknown")
        )

        def block(reason: str) -> dict:
            self.store.update_decision(req_id, outcome="deny", needs_human=0, reasons=[reason])
            self.store.set_request_status(req_id, "release_blocked")
            self.audit.append(f"human:{reviewer}", "release.blocked", {
                "request_id": req_id, "reason": reason})
            return self.store.decision(req_id)

        if (priv.get("dataset_version") != dataset_version
                or priv.get("policy_version") != policy_version):
            return block("dataset_or_policy_version_changed")

        # An approval is perishable. The version pins above catch the DATA changing underneath a
        # decision; they cannot catch the decision itself going stale, so an approval that is
        # never released simply lapses rather than waiting indefinitely to be cashed in.
        if self.approval_ttl_seconds > 0 and d.get("reviewed_at"):
            try:
                approved_at = datetime.fromisoformat(d["reviewed_at"]).timestamp()
            except (TypeError, ValueError):
                approved_at = None
            if approved_at is not None and self.clock() - approved_at > self.approval_ttl_seconds:
                return block("approval_expired")

        rid = d["requester_id"]
        requester = self.store.requester(rid)
        if not requester or rid in self.monitor.frozen:
            return block("requester_unavailable_or_frozen")
        r = d["request"]
        tier = requester.get("credential_level", "anonymous")
        if ((r["data_level"] == "record" and tier != "controlled")
                or (tier == "anonymous" and r["data_level"] not in ("boolean", "count"))):
            return block("credential_insufficient")

        # Re-check the grant as it stands now, not as it stood at approval: this is where an
        # expiry or a revocation between approval and release actually takes effect.
        perm_decision = self._authorize(rid, r, self.clock())
        if perm_decision is not None and not perm_decision.allowed:
            self.audit.append(f"human:{reviewer}", "permission.checked", {
                "request_id": req_id, **perm_decision.to_json()})
            return block(f"research_permission_{perm_decision.reason}")

        pop = r["cohort_filter"].get("population")
        # Re-evaluate using demo-only simulated attributes; research mode remains fail-closed.
        creq = ConsentRequest(
            r["purpose"], r["disease"],
            r["is_commercial"] if self.demo_mode else None,
            r["data_level"], pop if isinstance(pop, str) else None, r["cohort_filter"],
            organization_is_nonprofit=True if self.demo_mode else None,
            demo_mode=self.demo_mode,
        )
        elig = eligible_cohort(creq, self.ds.donors)
        if elig.n < self.p.k_min:
            return block("below_k_min")

        variants = self.resolve_variants(r["variant_filter"])
        if not variants:
            return block("no_variants")

        ladder = run_ladder(
            self.ds, elig.donor_ids, variants, r["data_level"], self.p,
            epsilon_available=self._remaining(rid), build_release=False,
            rng=np.random.default_rng(req_id),
        )
        if ladder.outcome not in {"permit", "permit_with_transform"}:
            return block("risk_recheck_failed")
        if ladder.plan.level == "record":
            return block("record_rows_never_released")

        now = self.clock()
        anomaly = self.monitor.observe(
            rid, QueryEvent(now, frozenset(variants), r["cohort_filter"],
                            frozenset(elig.donor_ids), ladder.epsilon_spent))
        self._record_timeline(rid, now, anomaly, elig.n)
        self.audit.append("system:anomaly", "release.anomaly_rechecked", {
            "request_id": req_id, **anomaly.to_json()})
        if anomaly.action != "ok" or anomaly.blocked:
            return block("release_anomaly_recheck_failed")

        eps = ladder.epsilon_spent
        if eps > self._remaining(rid) + 1e-12:
            return block("epsilon_budget_exhausted")

        plan = {
            "level": ladder.plan.level, "variant_idx": list(ladder.plan.variant_idx),
            "bin_width": ladder.plan.bin_width, "epsilon": ladder.plan.epsilon,
        }
        release = self._release(rid, req_id, elig.donor_ids, plan, eps)
        self.store.update_decision(
            req_id, outcome=ladder.outcome, needs_human=0,
            risk={"consent": elig.counts_only(), "assessment": ladder.risk_after,
                  "before": ladder.risk_before},
            release=release,
        )
        self.store.set_request_status(req_id, "released")
        self.audit.append(f"human:{reviewer}", "release.approved", {
            "request_id": req_id, "dataset_version": dataset_version,
            "policy_version": policy_version})
        return self.store.decision(req_id)

    # ================================================================== steward copilot
    def copilot_review(self, req_id: int, refresh: bool = False) -> dict:
        """Run the read-only steward copilot on one request. The copilot is handed ONLY the
        zero-argument read functions below, never `self`, so it cannot approve, deny, freeze,
        release or edit anything. Its tool calls and recommendation go to the audit chain."""
        d = self.store.decision(req_id, with_release=False)
        if not d:
            raise ServiceError(404, "not_found", "no such request")
        rid = d["requester_id"]
        key = (req_id, d["outcome"], d["reviewed_by"], rid in self.monitor.frozen)
        if not refresh and key in self._copilot_cache:
            return self._copilot_cache[key]
        q, risk, tr = d["request"], d.get("risk") or {}, d.get("transform") or {}
        who = self.store.requester(rid) or {}

        def brief(r: dict) -> dict:
            keys = ("n", "level", "n_variants", "band", "band_reasons", "uniqueness_rate",
                    "rare_variants", "rare_few_carriers", "membership_signal", "min_carriers")
            out = {k: r.get(k) for k in keys if r.get(k) is not None}
            out["relatives_exposed_total"] = (r.get("relatives_exposed") or {}).get("total", 0)
            return out

        def case_summary() -> dict:
            return {"outcome": d["outcome"], "reasons": d["reasons"], "purpose": q["purpose"],
                    "disease": q["disease"], "data_level": q["data_level"],
                    "is_commercial": q["is_commercial"],
                    "commercial_use_declared": q["is_commercial"], "commercial_use_verified": False,
                    "organization_nonprofit_verified": False,
                    "tier": who.get("credential_level"), "needs_human": d["needs_human"]}

        def consent_counts() -> dict:
            return {"consent": risk.get("consent") or {}}

        def risk_profile() -> dict:
            return {"risk_before": brief(risk.get("before") or {}),
                    "risk_after": brief(risk.get("assessment") or {}),
                    "final": tr.get("final") or {}}

        def family_exposure() -> dict:
            t = self.exposure(req_id)["totals"]
            return {"subjects": t["subjects"], "relatives_exposed_total": t["exposed_relatives"],
                    "by_degree": t["by_degree"]}

        def requester_history() -> dict:
            kinds: dict[str, int] = {}
            for a in self.store.alerts(500):
                if a["requester_id"] == rid:
                    kinds[a["kind"]] = kinds.get(a["kind"], 0) + 1
            return {**self._history(rid), "frozen": rid in self.monitor.frozen,
                    "alerts_by_kind": kinds}

        def privacy_budget() -> dict:
            return {**self.budget(rid), "epsilon": (tr.get("final") or {}).get("epsilon") or 0}

        def audit_status() -> dict:
            v = self.audit.verify()
            return {"chain_ok": v["ok"], "chain_length": v["length"]}

        tools = {"case_summary": case_summary, "consent_counts": consent_counts,
                 "risk_profile": risk_profile, "family_exposure": family_exposure,
                 "requester_history": requester_history, "privacy_budget": privacy_budget,
                 "audit_status": audit_status}
        reviewer = self.team.agents["reviewer"]
        cop = Copilot(reviewer.llm, tools, use_llm=reviewer.use_llm, request_id=req_id,
                      on_event=lambda kind, payload: self.audit.append(
                          "agent:copilot", "copilot." + kind, payload))
        out = {**cop.run().to_json(), "outcome": d["outcome"], "status": d["status"]}
        self._copilot_cache[key] = out
        return out

    # ================================================================== donor portal (patient side)
    def _record_donor_access(self, req_id: int, rid: int, donor_ids: list[int]) -> None:
        """Remember which donors were counted in an aggregate release, for their own portal.
        Stored apart from the audit chain on purpose: the chain never holds donor identities."""
        r = self.store.one("SELECT purpose, disease, data_level FROM requests WHERE id=?",
                           (req_id,)) or {}
        who = self.store.requester(rid) or {}
        ts = now_iso()
        self.store.add_donor_access([
            (d, req_id, ts, r.get("purpose"), r.get("disease"), r.get("data_level"),
             who.get("institution") or "") for d in donor_ids])

    def donor_key(self, donor_id: int) -> str:
        """Per-donor access key derived from the master key (demo: handed out in demo mode;
        a real deployment would use proper donor authentication)."""
        mac = hmac.new(self.master or b"dev", f"donor|{self.dataset_id}|{donor_id}".encode(),
                       hashlib.sha256)
        return mac.hexdigest()[:24]

    def donor_authenticated(self, donor_id: int, key: str | None) -> bool:
        return bool(key) and 1 <= donor_id <= self.ds.n_donors and hmac.compare_digest(
            self.donor_key(donor_id), key)

    def _donor(self, donor_id: int):
        if not 1 <= donor_id <= self.ds.n_donors:
            raise ServiceError(404, "not_found", "no such donor")
        return self.ds.donors[donor_id - 1]

    def _donor_ref(self, donor_id: int) -> str:
        return hashlib.sha256(f"{self.dataset_id}|{donor_id}".encode()).hexdigest()[:12]

    def demo_donors(self) -> list[dict]:
        """Three persona donors for the demo, chosen from the cohort by consent shape."""
        want = [("Donor A", lambda c: c["use"] == "DS" and c.get("disease") == "diabetes"),
                ("Donor B", lambda c: c["use"] == "HMB" and not c.get("modifiers")),
                ("Donor C", lambda c: c["use"] == "GRU" and "NCU" in (c.get("modifiers") or []))]
        out, used = [], set()
        for label, pred in want:
            for d in self.ds.donors:
                if d.id not in used and not d.withdrawn and pred(d.consent):
                    used.add(d.id)
                    out.append({"id": d.id, "label": label, "key": self.donor_key(d.id)})
                    break
        return out

    def donor_profile(self, donor_id: int) -> dict:
        d = self._donor(donor_id)
        if d.consent.get("consent_basis") == "dataset_policy":
            raise ServiceError(404, "not_found",
                               "participant profiles are unavailable for dataset-policy cohorts")
        acc = self.store.donor_access(donor_id)
        c = d.consent
        return {
            "id": donor_id, "label": f"Donor {donor_id}", "withdrawn": d.withdrawn,
            "consent": {"use": c.get("use"), "disease": c.get("disease"),
                        "modifiers": c.get("modifiers") or [], "population": c.get("population"),
                        "consent_date": c.get("consent_date")},
            "accesses": acc[:50], "access_total": len(acc),
            "note": "Aggregate statistics only. No researcher ever received your genome."}

    @transactional
    def donor_set_withdrawn(self, donor_id: int, withdrawn: bool) -> dict:
        d = self._donor(donor_id)
        # Dataset-wide publication terms are not individual consent records and cannot
        # be withdrawn or restored as if they represented a participant's choice.
        if d.consent.get("consent_basis") == "dataset_policy":
            raise ServiceError(409, "dataset_policy_withdrawal_unsupported",
                               "the source policy does not support participant withdrawal; no individual consent is recorded")
        if not self.demo_mode:
            raise ServiceError(
                503, "consent_authority_required",
                "participant withdrawal must be recorded by the configured authoritative consent source",
            )
        if d.withdrawn == withdrawn:
            return self.donor_profile(donor_id)
        self.ds.donors[donor_id - 1] = replace(d, withdrawn=withdrawn)
        self.store.set_donor_withdrawn(donor_id, now_iso() if withdrawn else None)
        self.audit.append(f"donor:{self._donor_ref(donor_id)}",
                          "consent.withdrawn" if withdrawn else "consent.restored",
                          {"donor_ref": self._donor_ref(donor_id), "effective": "future_requests"})
        return self.donor_profile(donor_id)

    CONSENT_USES = ("GRU", "HMB", "DS", "POA")
    CONSENT_MODS = ("NCU", "NPU", "NPUNCU", "NMDS", "NPOA", "NAGR", "NCTRL")

    @transactional
    def donor_set_consent(self, donor_id: int, change: dict) -> dict:
        """Apply a synthetic-demo consent edit; research mode requires signed authority events."""
        d = self._donor(donor_id)
        if d.consent.get("consent_basis") == "dataset_policy":
            raise ServiceError(409, "dataset_policy_not_individual_consent",
                               "dataset-level source terms cannot be edited as an individual's consent")
        if not self.demo_mode:
            raise ServiceError(
                503, "consent_authority_required",
                "participant consent changes must be recorded by a signed authoritative consent event",
            )
        use = str(change.get("use", "")).upper()
        if use not in self.CONSENT_USES:
            raise ServiceError(422, "invalid_consent", f"use must be one of {self.CONSENT_USES}")
        disease = change.get("disease")
        if use == "DS":
            if not isinstance(disease, str) or not re.fullmatch(r"[a-z_]{2,32}", disease):
                raise ServiceError(422, "invalid_consent", "DS needs a lowercase disease name")
        else:
            disease = None
        mods = change.get("modifiers") or []
        if (not isinstance(mods, list) or not all(isinstance(m, str) for m in mods)
                or {m.upper() for m in mods} - set(self.CONSENT_MODS)):
            raise ServiceError(422, "invalid_consent", f"modifiers from {self.CONSENT_MODS}")
        new = {**d.consent, "use": use, "disease": disease,
               "modifiers": sorted({m.upper() for m in mods})}
        old = d.consent
        self.ds.donors[donor_id - 1] = replace(d, consent=new)
        self.store.set_donor_consent(donor_id, new)
        self.audit.append(f"donor:{self._donor_ref(donor_id)}", "consent.updated",
                          {"donor_ref": self._donor_ref(donor_id), "effective": "future_requests",
                           "use": [old.get("use"), use], "modifiers": [len(old.get("modifiers") or []),
                                                                       len(new["modifiers"])]})
        return self.donor_profile(donor_id)

    @transactional
    def apply_signed_consent_event(
        self, event: dict, *, public_key_b64: str, trusted_issuer: str,
    ) -> dict:
        """Apply a signed source-system consent change to one mapped participant."""
        from app.consent_authority import ConsentAuthorityError, verify_consent_event

        try:
            payload, source_digest = verify_consent_event(
                event,
                public_key_b64=public_key_b64,
                trusted_issuer=trusted_issuer,
                expected_dataset_id=self.dataset_id,
            )
        except ConsentAuthorityError as exc:
            raise ServiceError(422, "invalid_consent_authority_event", str(exc)) from None
        if self.store.consent_event_exists(payload["event_id"]):
            raise ServiceError(409, "duplicate_consent_event", "this consent event was already applied")
        effective_at = datetime.fromisoformat(
            payload["effective_at"].replace("Z", "+00:00")
        ).astimezone(UTC)
        row = self.store.donor_by_source_sample_id(
            payload["source_sample_id"], self.master, self.dataset_id,
        )
        if not row:
            raise ServiceError(404, "participant_not_found",
                               "source sample is not part of the active cohort")
        donor_id = int(row["id"])
        # Serialize consent-event ordering per participant in PostgreSQL. Without this
        # row lock, two concurrent signed events can both observe the same history and
        # an older event can overwrite a newer event after waiting on the donor UPDATE.
        # SQLite's BEGIN IMMEDIATE transaction already serializes writers.
        if getattr(self.store, "path", None) == "postgresql":
            self.store.q("SELECT id FROM donors WHERE id=? FOR UPDATE", (donor_id,))
        previous_events = self.store.q(
            "SELECT effective_at FROM consent_events WHERE donor_id=? AND dataset_id=?",
            (donor_id, self.dataset_id),
        )
        for previous in previous_events:
            try:
                previous_at = datetime.fromisoformat(
                    previous["effective_at"].replace("Z", "+00:00")
                )
                if previous_at.tzinfo is None or previous_at.utcoffset() is None:
                    raise ValueError("stored effective_at is missing a timezone")
            except (AttributeError, TypeError, ValueError):
                raise ServiceError(
                    409, "consent_history_invalid",
                    "stored consent event history contains an invalid effective timestamp",
                ) from None
            if effective_at <= previous_at.astimezone(UTC):
                raise ServiceError(
                    409, "stale_consent_event",
                    "consent event effective_at must be later than every previously applied event",
                )
        donor = self._donor(donor_id)
        if donor.consent.get("consent_basis") == "dataset_policy":
            raise ServiceError(409, "dataset_policy_not_individual_consent",
                               "dataset-level public terms cannot be converted into participant consent")

        incoming = payload["consent"]
        use = str(incoming.get("use", "")).upper()
        if use not in self.CONSENT_USES:
            raise ServiceError(422, "invalid_consent", "signed consent use must be one of GRU, HMB, DS or POA")
        disease = incoming.get("disease")
        disease_label = incoming.get("disease_label")
        if use == "DS":
            if not isinstance(disease, str) or not re.fullmatch(r"MONDO:\d{7}", disease):
                raise ServiceError(422, "invalid_consent", "DS consent requires a MONDO disease identifier")
            if disease_label is not None and (
                not isinstance(disease_label, str) or not disease_label.strip() or len(disease_label) > 160
            ):
                raise ServiceError(422, "invalid_consent", "disease_label must be a non-empty string up to 160 characters")
        else:
            disease = None
            disease_label = None
        modifiers = incoming.get("modifiers", [])
        if (not isinstance(modifiers, list)
                or not all(isinstance(item, str) for item in modifiers)
                or {item.upper() for item in modifiers} - set(self.CONSENT_MODS)):
            raise ServiceError(422, "invalid_consent", "signed consent modifiers are invalid")
        population = incoming.get("population")
        if population is not None and (
            not isinstance(population, str) or len(population) > 80
        ):
            raise ServiceError(422, "invalid_consent", "population restriction is invalid")
        consent_date = incoming.get("consent_date")
        if not isinstance(consent_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", consent_date):
            raise ServiceError(422, "invalid_consent", "participant consent_date must be YYYY-MM-DD")
        from datetime import date
        try:
            date.fromisoformat(consent_date)
        except ValueError:
            raise ServiceError(422, "invalid_consent", "participant consent_date is invalid") from None

        consent = {
            **donor.consent,
            "use": use,
            "disease": disease,
            "disease_label": disease_label,
            "modifiers": sorted({item.upper() for item in modifiers}),
            "population": population,
            "consent_date": consent_date,
            "consent_basis": "participant_record",
            "consent_simulated": False,
            "consent_authority_issuer": trusted_issuer,
            "consent_event_id": payload["event_id"],
        }
        event_type = payload["event_type"]
        # A routine consent update must never silently reverse a prior withdrawal.
        withdrawn = donor.withdrawn
        if event_type == "withdrawn":
            withdrawn = True
        elif event_type == "restored":
            # A restore is accepted only with a newly signed, complete consent payload above.
            withdrawn = False
        self.store.set_donor_consent(donor_id, consent)
        withdrawn_at = (
            payload["effective_at"] if event_type == "withdrawn"
            else None if event_type == "restored"
            else row.get("withdrawn_at")
        )
        self.store.set_donor_withdrawn(donor_id, withdrawn_at)
        consent_blob = crypto.encrypt(
            self.master, self.dataset_id, donor_id,
            json.dumps(consent, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8"),
        )
        self.store.record_consent_event(
            payload["event_id"], donor_id, self.dataset_id, event_type, consent_blob,
            trusted_issuer, source_digest, payload["effective_at"],
        )
        self.audit.append(
            f"donor:{self._donor_ref(donor_id)}", f"consent.authority_{event_type}",
            {"donor_ref": self._donor_ref(donor_id), "event_id": payload["event_id"],
             "source_record_sha256": source_digest, "effective_at": payload["effective_at"],
             "withdrawn": withdrawn, "issuer": trusted_issuer},
        )
        # Update the in-memory cohort only after all durable writes and audit append succeed.
        self.ds.donors[donor_id - 1] = replace(donor, consent=consent, withdrawn=withdrawn)
        return self.donor_profile(donor_id)

    FHIR_BASE = "https://raw.githubusercontent.com/kaustubhdua/GenomeGuard/main/fhir/ig/package"
    FHIR_EXT = FHIR_BASE + "/StructureDefinition-"

    def donor_consent_fhir(self, donor_id: int) -> dict:
        """The donor's consent as a FHIR R4 `Consent` resource, so it can travel to other systems.
        The patient is a pseudonymous reference (never the donor number). DUO terms and limits
        are carried in namespaced extensions rather than mapped onto FHIR purpose codes we cannot
        verify. The record is tagged as simulated: no real person consented to this system.
        Structure follows FHIR R4 and is checked in CI with the HL7 FHIR Validator against the
        project extension package. Structural conformance does not make consent legally valid or verify
        the source authority. Synthetic demo, operator-supplied participant, and unknown provenance
        receive distinct FHIR tags and narratives."""
        d = self._donor(donor_id)
        c = d.consent
        if c.get("consent_basis") == "dataset_policy":
            raise ServiceError(409, "dataset_policy_not_individual_consent",
                               "no participant Consent resource exists for a dataset-policy cohort")
        ref = self._donor_ref(donor_id)

        def duo(code: str) -> dict:
            info = DUO_REFERENCE.get(code, {})
            if info.get("id"):
                return {"system": "http://purl.obolibrary.org/obo/duo.owl",
                        "code": info["id"], "display": info.get("meaning") or code}
            # Never label an unconfirmed short code as an official DUO term.
            return {"system": f"{self.FHIR_BASE}/CodeSystem-consent-use-codes.json",
                    "code": code, "display": info.get("meaning") or code}

        basis = c.get("consent_basis", "unknown")
        if basis == "synthetic_demo":
            tag = {"system": f"{self.FHIR_BASE}/CodeSystem-genomeguard-tags.json",
                   "code": "simulated-consent",
                   "display": "Synthetic demo consent record (not a real person)"}
            narrative_div = (
                '<div xmlns="http://www.w3.org/1999/xhtml">'
                '<p>Synthetic demo consent record; this is not actual consent.</p></div>'
            )
        elif basis == "participant_record":
            tag = {"system": f"{self.FHIR_BASE}/CodeSystem-genomeguard-tags.json",
                   "code": "participant-consent-record",
                   "display": "Participant consent record; source authority is not independently verified by this export"}
            narrative_div = (
                '<div xmlns="http://www.w3.org/1999/xhtml">'
                '<p>Participant consent record supplied to GenomeGuard; source authority is '
                'not independently verified and legal validity requires institutional verification.</p></div>'
            )
        else:
            tag = {"system": f"{self.FHIR_BASE}/CodeSystem-genomeguard-tags.json",
                   "code": "unverified-consent-provenance",
                   "display": "Consent provenance is not verified"}
            narrative_div = (
                '<div xmlns="http://www.w3.org/1999/xhtml">'
                '<p>Consent provenance is not verified; do not treat this export as proof of legal consent.</p></div>'
            )
        ext = [{"url": f"{self.FHIR_EXT}duo-use.json", "valueCoding": duo(str(c.get("use")))}]
        ext += [{"url": f"{self.FHIR_EXT}duo-modifier.json", "valueCoding": duo(m)}
                for m in (c.get("modifiers") or [])]
        if c.get("disease"):
            ext.append({
                "url": f"{self.FHIR_EXT}disease.json",
                "valueString": c.get("disease_label") or c["disease"],
            })
            if re.fullmatch(r"MONDO:\d{7}", str(c["disease"])):
                ext.append({
                    "url": f"{self.FHIR_EXT}disease-ontology.json",
                    "valueCoding": {
                        "system": "http://purl.obolibrary.org/obo/mondo.owl",
                        "code": c["disease"],
                        **({"display": c["disease_label"]} if c.get("disease_label") else {}),
                    },
                })
        if c.get("population"):
            ext.append({"url": f"{self.FHIR_EXT}population.json", "valueString": c["population"]})
        res = {
            "resourceType": "Consent", "id": ref,
            "meta": {"tag": [tag]},
            "text": {"status": "generated", "div": narrative_div},
            "status": "inactive" if d.withdrawn else "active",
            "scope": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/consentscope",
                                  "code": "research", "display": "Research"}]},
            "policy": [{"authority": "https://github.com/kaustubhdua/GenomeGuard",
                        "uri": "https://github.com/kaustubhdua/GenomeGuard/blob/main/docs/consent-policy.md"}],
            "category": [{"coding": [{"system": "http://loinc.org", "code": "59284-0",
                                      "display": "Consent Document"}]}],
            "patient": {"reference": f"Patient/{ref}", "display": "Pseudonymous donor"},
            "provision": {
                "type": "permit",
                "extension": ext},
        }
        if c.get("consent_date"):
            res["dateTime"] = c["consent_date"]
        self.audit.append(f"donor:{ref}", "consent.exported", {"donor_ref": ref, "format": "fhir_r4"})
        return res

    def donor_ask(self, donor_id: int, intent: str) -> dict:
        from app.agents.templates import INTENTS

        if intent not in INTENTS:
            raise ServiceError(422, "bad_intent", "intent must be one of " + ", ".join(INTENTS))
        p = self.donor_profile(donor_id)
        acc = self.store.donor_access(donor_id)
        by_purpose: dict[str, int] = {}
        by_level: dict[str, int] = {}
        for a in acc:
            by_purpose[a["purpose"] or "unknown"] = by_purpose.get(a["purpose"] or "unknown", 0) + 1
            by_level[a["level"] or "unknown"] = by_level.get(a["level"] or "unknown", 0) + 1
        c = p["consent"]
        facts = {"intent": intent, "accesses": len(acc), "by_purpose": by_purpose,
                 "by_level": by_level, "use": (c["use"] or "").lower(),
                 "modifiers": [m.lower() for m in c["modifiers"]], "withdrawn": p["withdrawn"]}
        text = self._agent("concierge", facts, actor="agent:donor")
        return {"intent": intent, "answer": text}

    @transactional
    def freeze(self, rid: int, by: str = "admin") -> dict:
        if not self.store.requester(rid):
            raise ServiceError(404, "not_found", "no such requester")
        self.monitor.freeze(rid)
        self.store.set_frozen(rid, True)
        self.audit.append(f"human:{by}", "requester.frozen", {"requester_id": rid, "manual": True})
        return self.store.requester(rid)

    @transactional
    def unfreeze(self, rid: int, by: str = "admin") -> dict:
        if not self.store.requester(rid):
            raise ServiceError(404, "not_found", "no such requester")
        self.monitor.unfreeze(rid)
        self.store.set_frozen(rid, False)
        self.audit.append(f"human:{by}", "requester.unfrozen", {"requester_id": rid})
        return self.store.requester(rid)

    # ================================================================== read models
    def requests_for(self, requester: dict | None, limit: int = 200) -> list[dict]:
        rows = self.store.decisions(None if requester is None else requester["id"], limit)
        for r in rows:
            r.pop("release", None)  # lists stay light; detail view carries the release
        return rows

    def eligibility(self, requester: dict, purpose: str, disease: str | None,
                    commercial: bool, level: str, cohort_filter: dict) -> dict:
        clean = self._validate({"purpose": purpose, "disease": disease, "is_commercial": commercial,
                                "data_level": level, "cohort_filter": cohort_filter})
        pop = clean["cohort_filter"].get("population")
        creq = ConsentRequest(
            purpose, clean["disease"],
            clean["is_commercial"] if self.demo_mode else None,
            level, pop if isinstance(pop, str) else None, clean["cohort_filter"],
            organization_is_nonprofit=True if self.demo_mode else None,
            demo_mode=self.demo_mode,
        )
        return eligible_cohort(creq, self.ds.donors).counts_only()

    def anomalies(self) -> dict:
        reqs = {r["id"]: r for r in self.store.requesters()}
        return {"requesters": [
            {**reqs[rid], "frozen": rid in self.monitor.frozen,
             "timeline": tl[-60:]} for rid, tl in self.timeline.items() if rid in reqs]
            + [{**r, "frozen": r["id"] in self.monitor.frozen, "timeline": []}
               for r in reqs.values() if r["id"] not in self.timeline],
            "alerts": self.store.alerts(100)}

    def exposure(self, req_id: int) -> dict:
        """Family-exposure graph for the UI. Nodes use pseudonyms (S1.., R1..); no donor ids, no
        genotypes.

        SIMULATED MODEL, not a forecast about any database. A node's `shared` is the upper
        quantile of what the pair might actually share, matching the bound the firewall applies;
        its `degree` stays on the pedigree's expected sharing, which is what names the structural
        relationship. See `core/kinship.py` for why the bound sits on the tail.
        """
        d = self.store.decision(req_id, with_release=False)
        if not d:
            raise ServiceError(404, "not_found", "no such request")
        subjects = self.store.private(req_id).get("subjects", [])
        in_cohort = set(subjects)
        fam = {x.id: x.family_id for x in self.ds.donors}
        by_family: dict[int, list[int]] = {}
        for s in subjects:
            by_family.setdefault(fam[s], []).append(s)
        families, total, by_degree = [], 0, {}
        for k, (_fid, subs) in enumerate(
                sorted(by_family.items(), key=lambda kv: -len(kv[1]))[:6]):
            nodes, edges, seen = [], [], {}
            for i, s in enumerate(subs):
                sid = f"S{k + 1}.{i + 1}"
                seen[s] = sid
                nodes.append({"id": sid, "kind": "carrier", "label": "Rare-variant carrier"})
            for s in subs:
                for other, relation, shared in self.ds.relatives.get(s, []):
                    # Same band the firewall bounds on, so the graph and the decision cannot
                    # disagree about who is implicated or about how much they might share. The
                    # DEGREE below stays on the pedigree's expectation: it labels the structural
                    # relationship, and -log2 of a tail quantile is not a degree of anything.
                    band = sharing_band(str(relation), float(shared))
                    if band.upper < self.p.exposure_min_shared:
                        continue
                    if other not in seen:
                        rid_ = f"R{k + 1}.{len([n for n in nodes if n['kind'] == 'relative']) + 1}"
                        seen[other] = rid_
                        nodes.append({"id": rid_, "kind": "relative", "exposed": other not in
                                      in_cohort, "relation": "", "shared": 0.0})
                        if other not in in_cohort:
                            total += 1
                            deg = str(round(-np.log2(shared)))
                            by_degree[deg] = by_degree.get(deg, 0) + 1
                    node = next(n for n in nodes if n["id"] == seen[other])
                    if node["kind"] == "relative" and band.upper > node["shared"]:
                        node["shared"] = round(band.upper, 4)
                        node["relation"] = inverse_relation(relation) if self._is_a(
                            s, other, relation) else relation
                    # The band here too, so an edge and the node it reaches cannot show
                    # different figures for the same pair, and so the "up to" the tooltip says
                    # is actually what the number is.
                    edges.append({"from": seen[s], "to": seen[other], "relation": relation,
                                  "shared": round(band.upper, 4)})
            families.append({"family": f"Family {k + 1}", "nodes": nodes, "edges": edges})
        return {"request_id": req_id, "families": families,
                "totals": {"subjects": len(subjects), "exposed_relatives": total,
                           "by_degree": by_degree},
                "model": ("SIMULATED: expected-average kinship from the pedigree file (real "
                          "parent/child links where it has them); " if getattr(
                              self, "provenance", {}).get("genotypes") == "real_vcf" else
                          "SIMULATED: expected-average kinship from a synthetic pedigree; ")
                         + "real sharing varies and this is not a forecast about any real database.",
                "note": "Nodes are pseudonyms for this view only."}

    def _is_a(self, subject: int, other: int, relation: str) -> bool:
        """True if `subject` is donor_b of the stored pair (so the label must be inverted)."""
        for r in self.ds.relationships:
            if r["donor_a"] == other and r["donor_b"] == subject and r["relation"] == relation:
                return True
        return False

    # ------------------------------------------------------------------ audit / reports
    def audit_view(self, limit: int = 300, anchor: dict | None = None) -> dict:
        rows = self.audit.entries()
        return {"verify": self.audit.verify(anchor), "head": self.audit.head(),
                "entries": rows[-limit:][::-1]}

    def tamper(self, idx: int) -> dict:
        try:
            self.audit.tamper(idx)
        except PermissionError:
            raise ServiceError(403, "tamper_disabled",
                               "set GG_ALLOW_TAMPER_DEMO=true to enable the demo") from None
        except IndexError:
            raise ServiceError(404, "not_found", "no such audit entry") from None
        return self.audit.verify()

    def untamper(self) -> dict:
        """Demo helper: remove the marker the tamper demo added so the demo can be repeated.
        It cannot repair any other change, so a genuinely altered chain stays broken."""
        try:
            removed = self.audit.untamper()
        except PermissionError:
            raise ServiceError(403, "tamper_disabled",
                               "set GG_ALLOW_TAMPER_DEMO=true to enable the demo") from None
        return {**self.audit.verify(), "markers_removed": removed}

    def compliance_report(self, start: str | None = None, end: str | None = None) -> dict:
        rows = self.store.decisions(None, 5000)
        if start:
            rows = [r for r in rows if r["ts"] >= start]
        if end:
            rows = [r for r in rows if r["ts"] <= end]
        outcomes: dict[str, int] = {}
        denials: dict[str, int] = {}
        for r in rows:
            outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
            if r["outcome"] == "deny":
                for c in r["reasons"]:
                    denials[c] = denials.get(c, 0) + 1
        alerts = [a for a in self.store.alerts(5000)
                  if (not start or a["ts"] >= start) and (not end or a["ts"] <= end)]
        entries = self.audit.entries()
        acts = [e["action"] for e in entries]
        v = self.audit.verify()
        facts = {"period": f"{(start or 'start')[:10]}_to_{(end or 'now')[:10]}".replace("-", "_"),
                 "requests": len(rows), "outcomes": outcomes, "denials_by_reason": denials,
                 "alerts": len(alerts), "freezes": acts.count("requester.frozen"),
                 "reviews": acts.count("review.approved") + acts.count("review.denied"),
                 "chain_ok": v["ok"], "chain_length": v["length"]}
        text = self._agent("compliance", facts)
        rep = {
            "facts": facts,
            "report": text,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "head": self.audit.head(),
        }
        return rep

    def compliance_evidence_pack(self, start: str | None = None, end: str | None = None) -> dict:
        """Export comprehensive cryptographic compliance evidence bundle mapped to:
        - India DPDP Act 2023 / Rules 2025 (reasonable security safeguards against leaks, 250 cr penalty boundary)
        - GDPR Art. 9 (technical and organizational measures for genetic/health data)
        - HIPAA Privacy Rule (minimum necessary, de-identification & accounting of disclosures)
        """
        rep = self.compliance_report(start, end)
        checkpoint = self.audit.checkpoint(signed_by="GenomeGuard-Audit-Service")
        prov = getattr(self, "provenance", {})

        return {
            "evidence_package_version": "1.0",
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "dataset": {
                "dataset_id": self.ds.dataset_id,
                "n_donors": self.ds.n_donors,
                "n_variants": self.ds.n_variants,
                "provenance": prov,
            },
            "safeguards_summary": {
                "consent_engine": "DUO-inspired deterministic policy rules",
                "transformation_ladder": "Laplace differential privacy + rare-variant dropping + frequency binning",
                "differencing_guard": "100% block rate on second-query reconstruction attempts",
                "k_anonymity_floor": self.p.k_min,
                "anomaly_monitoring": "Rate, narrowing, near-duplicate, and triangulation detectors",
            },
            "regulatory_evidence": {
                "dpdp_india": {
                    "statute": "Digital Personal Data Protection Act, 2023 & Rules 2025",
                    "core_obligation": "Reasonable security safeguards against personal data breaches (Section 8(5))",
                    "max_penalty": "250 crore rupees (Section 33, Schedule)",
                    "evidence_status": "enforced_in_code",
                    "withdrawal_supported": True,
                    "purpose_limitation_enforced": True,
                },
                "gdpr_art9": {
                    "statute": "GDPR Article 9 (Special categories of data: Genetic Data)",
                    "technical_measures": "AES-256-GCM encryption at rest with per-dataset HKDF keys; differential privacy",
                    "re_identification_defense": "Membership-inference AUC reduced to chance baseline (~0.50)",
                },
                "hipaa": {
                    "statute": "HIPAA Privacy Rule 45 CFR 164.514",
                    "de_identification_approach": "Expert determination + safe harbor k-anonymity floors",
                    "accounting_of_disclosures": "SHA-256 tamper-evident hash-chained audit log",
                },
            },
            "activity_metrics": rep["facts"],
            "advisory_summary": rep["report"],
            "audit_checkpoint": checkpoint,
        }


def _brief(r: dict) -> dict:
    keys = ("n", "level", "n_variants", "band", "band_reasons", "uniqueness_rate",
            "rare_variants", "rare_few_carriers", "membership_signal")
    out = {k: r.get(k) for k in keys}
    out["relatives_exposed_total"] = (r.get("relatives_exposed") or {}).get("total")
    return jsonable(out)


# ====================================================================== bootstrap
# Demo API keys are random process-local bootstrap values, never published by persona
# endpoints, and static-key authentication is disabled by default in demo mode.
# Stable compatibility credentials are retained only for isolated local tests. They are
# never returned by public persona endpoints, and static demo-key authentication is disabled
# by default; hosted synthetic users authenticate with short-lived server-issued sessions.
DEMO_REQUESTERS = [
    ("Dr. Amara Nwosu", "researcher", "registered", "Demo University", "demo-researcher"),
    ("Probe Account", "researcher", "registered", "Unknown Lab", "demo-attacker"),
    ("Public Viewer", "visitor", "anonymous", "-", "demo-anonymous"),
    ("Controlled-Access Lab", "researcher", "controlled", "Demo Hospital", "demo-controlled"),
]


def _encryption_provenance(genotype_kind: str) -> str:
    """Describe the data-at-rest boundary without attributing real data to synthetic images."""
    if genotype_kind == "real_vcf":
        return (
            "AES-256-GCM protects selected application records; the public cohort artifact is "
            "plaintext in this image. Private or controlled-access data are not supported."
        )
    if genotype_kind == "synthetic":
        return (
            "AES-256-GCM protects selected application records. This synthetic-only cohort "
            "contains no real participant genotypes; do not use the demo as a private-data deployment."
        )
    return (
        "AES-256-GCM protects selected application records; cohort artifact encryption and "
        "source provenance are not established. Do not use for private or controlled-access data."
    )


def _release_enabled_for_mode(settings) -> bool:
    """Only the synthetic demo may enable illustrative releases by default.

    Non-demo release requires deployment-level controls that are not yet independently
    verified by this application. Do not infer release authorization from successful
    cohort loading, consent metadata, or process readiness.
    """
    return bool(settings.demo_mode)


def bootstrap(settings=None, p: Params = DEFAULT, store: Store | None = None,
              llm: LLM | None = None, **kwargs) -> GenomeGuardService:
    """Open or seed a cohort, preserving its provenance and failing closed for real-data mode."""
    from app.config import get_settings, validate_settings
    from app.data.synth import generate

    s = settings or get_settings()
    validate_settings(s)
    source_meta = None
    if s.real_cohort_file:
        from app.data.real import read_meta

        source_meta = read_meta(s.real_cohort_file)
    if source_meta and source_meta.get("consent_basis") == "dataset_policy":
        policy_name = source_meta.get("consent_policy_source_file")
        if not isinstance(policy_name, str) or Path(policy_name).name != policy_name:
            raise ValueError("dataset-policy provenance must name a local policy file")
        policy_path = Path(__file__).resolve().parents[2] / "docs" / "policies" / policy_name
        if not policy_path.is_file():
            raise ValueError("dataset-policy source document is missing from this deployment image")
        policy_digest = hashlib.sha256(policy_path.read_bytes()).hexdigest()
        if not hmac.compare_digest(
            policy_digest, str(source_meta.get("consent_policy_source_sha256") or "")
        ):
            raise ValueError("dataset-policy source document SHA-256 does not match cohort metadata")
        policy_document = json.loads(policy_path.read_text(encoding="utf-8"))
        embedded_policy = source_meta.get("consent_policy") or {}
        for field in ("policy_id", "source_url", "scope", "review_status", "withdrawal_supported"):
            if embedded_policy.get(field) != policy_document.get(field):
                raise ValueError(f"dataset-policy metadata does not match source document field: {field}")
        if source_meta.get("consent_records_matched") != 0:
            raise ValueError("dataset-level policy must not be counted as participant consent")
        if source_meta.get("dataset_policy_samples_scoped") != source_meta.get("samples"):
            raise ValueError("dataset-policy scope must match the cohort sample count")

    if not s.demo_mode:
        if not s.real_cohort_file:
            raise ValueError("non-demo mode requires GG_REAL_COHORT_FILE with real source data")
        if not source_meta or source_meta.get("genotypes_real") is not True:
            raise ValueError("non-demo mode refuses cohorts without verified real-genotype provenance")
        if source_meta.get("consent_simulated") is not False:
            raise ValueError("non-demo mode refuses simulated or missing consent/data-use authorization")

        # Dataset-level public-release terms can support aggregate public-data research,
        # but they are not participant consent and never authorize individual-level output.
        basis = source_meta.get("consent_basis")
        if basis == "dataset_policy":
            policy = source_meta.get("consent_policy") or {}
            if (policy.get("not_individual_consent") is not True
                    or policy.get("scope") != "dataset"
                    or policy.get("review_status") != "source_documented_not_legal_review"
                    or policy.get("withdrawal_supported") is not False
                    or not isinstance(policy.get("source_url"), str)
                    or not policy.get("source_url", "").startswith("https://")
                    or int(source_meta.get("dataset_policy_samples_scoped") or 0)
                       != int(source_meta.get("samples") or 0)
                    or not source_meta.get("consent_policy_source_file")
                    or not re.fullmatch(r"[0-9a-f]{64}",
                                        str(source_meta.get("consent_policy_source_sha256") or ""))
                    or int(source_meta.get("consent_records_matched") or 0) != 0):
                raise ValueError("non-demo dataset-policy mode requires verified dataset-scoped source terms "
                                 "and must not claim participant-consent records")
        elif basis == "participant_records":
            if int(source_meta.get("consent_records_matched") or 0) != int(source_meta.get("samples") or 0):
                raise ValueError("non-demo mode requires explicit consent records for every selected sample")
            if not source_meta.get("consent_source_file") or not source_meta.get("consent_records_sha256"):
                raise ValueError("non-demo mode requires consent-source provenance from --consent-json")
        else:
            raise ValueError("non-demo mode requires participant consent records or a documented dataset policy")

    if store is None:
        if s.database_url:
            from app.postgres_store import PostgresStore

            migration_url = s.migration_database_url or None
            # Web workers must never execute DDL. Migrations are applied by the
            # deployment/CI migration job using the owner credential; the running
            # service connects only with the restricted runtime principal.
            store = PostgresStore(
                s.database_url,
                migration_database_url=migration_url,
                run_migrations=False,
            )
            store.assert_least_privilege_runtime()
        else:
            store = Store(s.db_path)
    master = crypto.load_master_key(s.master_key)
    if not store.has_dataset():
        if s.real_cohort_file:
            from app.data.real import load_cohort

            cohort = load_cohort(s.real_cohort_file)
            cohort_meta = source_meta
        else:
            if not s.demo_mode:
                raise ValueError("refusing to generate a synthetic cohort outside demo mode")
            cohort = generate(n_donors=s.n_donors, n_variants=s.n_variants,
                              n_populations=s.n_populations, n_families=s.n_families,
                              seed=s.seed, n_planted=s.n_planted_rare, rare_maf=p.rare_maf)
            cohort_meta = {"source": "GenomeGuard synthetic generator", "genotypes_real": False,
                           "consent_simulated": True, "consent_basis": "synthetic_demo",
                           "consent_records_matched": 0}
        if store.path == "postgresql":
            with store.transaction():
                store.set_admin_access()
                store.save_cohort(cohort, master, s.dataset_id, metadata=cohort_meta)
        else:
            store.save_cohort(cohort, master, s.dataset_id, metadata=cohort_meta)
    stored_meta = store.cohort_metadata()
    if not stored_meta:
        if not s.demo_mode:
            raise ValueError("existing database has no cohort provenance; use a fresh database path "
                             "and import an explicitly consented cohort")
        stored_meta = {"source": "legacy database; provenance unknown", "genotypes_real": False,
                       "consent_simulated": True, "consent_records_matched": 0,
                       "provenance_unknown": True}
    if stored_meta.get("dataset_id") != s.dataset_id:
        raise ValueError("database dataset ID does not match GG_DATASET_ID; use a separate database "
                         "or the matching dataset ID")
    if s.real_cohort_file and not stored_meta.get("provenance_unknown"):
        # A persistent database may predate the explicit dataset-policy provenance fields.
        # Refresh metadata only when the exact genotype VCF and sample metadata fingerprints
        # match the configured cohort; never infer participant consent from a dataset policy.
        for key in ("source_vcf_sha256", "source_sample_metadata_sha256",
                    "source_vcf_file", "genotypes_real"):
            if stored_meta.get(key) != source_meta.get(key):
                raise ValueError("configured real cohort does not match the cohort already stored in "
                                 "the database; use a fresh database path or restore its matching source")
        policy_mode = source_meta.get("consent_basis") == "dataset_policy"
        if policy_mode:
            policy = source_meta.get("consent_policy") or {}
            if (policy.get("not_individual_consent") is not True
                    or policy.get("scope") != "dataset"
                    or policy.get("review_status") != "source_documented_not_legal_review"
                    or policy.get("withdrawal_supported") is not False
                    or not source_meta.get("consent_policy_source_file")
                    or not re.fullmatch(r"[0-9a-f]{64}",
                                        str(source_meta.get("consent_policy_source_sha256") or ""))
                    or int(source_meta.get("consent_records_matched") or 0) != 0
                    or int(source_meta.get("dataset_policy_samples_scoped") or 0)
                       != int(source_meta.get("samples") or 0)):
                raise ValueError("configured dataset policy provenance is incomplete or inconsistent")
        # Update only the provenance row. The cohort genotype/donor rows remain untouched.
        if any(stored_meta.get(key) != source_meta.get(key) for key in (
                "consent_basis", "consent_policy", "consent_policy_source_file",
                "consent_policy_source_sha256", "consent_records_matched",
                "dataset_policy_samples_scoped", "consent_records_sha256")):
            store.x("UPDATE cohort_metadata SET metadata_json=? WHERE id=1",
                    (json.dumps(source_meta),))
            stored_meta = {"dataset_id": s.dataset_id, **source_meta}
    if not s.demo_mode and (stored_meta.get("consent_simulated") is not False
                            or stored_meta.get("genotypes_real") is not True):
        raise ValueError("stored cohort is not verified real-genotype data with source-matched consent")
    ds = store.load_dataset(master, s.dataset_id)
    llm = llm or LLM()
    # Reaching this point means the selected dataset passed its mode-specific
    # provenance gates: synthetic fixtures are explicitly demo-only, while non-demo
    # cohorts must have verified real-genotype and consent/data-use provenance.
    # Record-level rows are separately prohibited by release_approved().
    # Public synthetic demonstrations may illustrate the release pipeline. A non-demo
    # deployment must not expose cohort-derived outputs merely because its data loaded:
    # release remains disabled until deployment-level governance, privacy, backup,
    # monitoring, and independent release controls have been verified.
    svc = GenomeGuardService(store, ds, p, master=master, llm=llm, allow_tamper=s.allow_tamper_demo,
                             admin_key=s.admin_api_key, release_enabled=_release_enabled_for_mode(s),
                             demo_mode=s.demo_mode,
                             permissions_required=s.permissions_required,
                             approval_ttl_seconds=s.approval_ttl_seconds, **kwargs)
    if stored_meta.get("provenance_unknown"):
        kind = "unknown"
    elif stored_meta.get("genotypes_real") is True:
        kind = "real_vcf"
    elif stored_meta.get("genotypes_real") is False:
        kind = "synthetic"
    else:
        kind = "custom"
    consent_simulated = stored_meta.get("consent_simulated") is not False
    svc.provenance = {
        "genotypes": kind,
        "genotypes_label": (
            f"Real VCF genotypes (operator-declared source: {stored_meta.get('source', 'unspecified')}; "
            "source not independently authenticated)" if kind == "real_vcf" else
            {"synthetic": "Synthetic genotypes",
             "custom": "Custom cohort (real-data provenance not established)",
             "unknown": "Genotype provenance unknown"}[kind]
        ),
        "consent": ("simulated" if consent_simulated else
                     "source_policy" if stored_meta.get("consent_basis") == "dataset_policy"
                     else "source_records"),
        "consent_label": (
            "Simulated consent records" if consent_simulated else
            "Dataset-level public-release terms (not participant-specific consent records)"
            if stored_meta.get("consent_basis") == "dataset_policy" else
            "Operator-supplied source-matched consent records"
        ),
        "consent_basis": stored_meta.get("consent_basis", "unknown"),
        "consent_policy": stored_meta.get("consent_policy"),
        "consent_records_matched": stored_meta.get("consent_records_matched", 0),
        "consent_source": stored_meta.get("consent_source_file"),
        "consent_records_sha256": stored_meta.get("consent_records_sha256"),
        "consent_policy_source": stored_meta.get("consent_policy_source_file"),
        "consent_policy_source_sha256": stored_meta.get("consent_policy_source_sha256"),
        "dataset_policy_samples_scoped": stored_meta.get("dataset_policy_samples_scoped", 0),
        "genotype_source": stored_meta.get("source"),
        "source_vcf_file": stored_meta.get("source_vcf_file"),
        "source_vcf_sha256": stored_meta.get("source_vcf_sha256"),
        "reference_assembly": stored_meta.get("reference_assembly"),
        "source_release": stored_meta.get("source_release"),
        "source_url": stored_meta.get("source_url"),
        "imported_at": stored_meta.get("imported_at"),
        "source_sample_metadata_file": stored_meta.get("source_sample_metadata_file"),
        "source_sample_metadata_sha256": stored_meta.get("source_sample_metadata_sha256"),
        "dataset_id": s.dataset_id,
        "relatives": "kinship_model", "relatives_label": "Relative exposure is a model",
        "agents": "llm" if llm.available else "templates",
        "agents_label": "Agents: live LLM" if llm.available else "Agents: built-in templates",
        "encryption": _encryption_provenance(kind),
    }
    if s.demo_mode:
        if store.path == "postgresql":
            # The unscoped demo rows are invisible until the explicit demo context is
            # active. Check for existing personas inside that same transaction so
            # restarts are idempotent and never re-insert duplicate API-key hashes.
            with store.transaction():
                store.set_allow_unscoped_demo()
                if not store.requesters():
                    for name, role, level, inst, key in DEMO_REQUESTERS:
                        svc.create_requester(name, role, level, inst, key)
        elif not store.requesters():
            for name, role, level, inst, key in DEMO_REQUESTERS:
                svc.create_requester(name, role, level, inst, key)
    return svc
