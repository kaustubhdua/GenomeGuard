import { stewardApi, state } from "../api.js";
import { h, row, badge, notice, errorText, when, pct, reasonText } from "../ui.js";

// The two-institution walkthrough. The page's job is to make one idea legible: each answer was
// reasonable, and the harm is in the combination. So the acts are laid out as a timeline, and the
// refusal is shown twice -- once as the requester receives it, once as a steward sees it -- because
// the gap between those two views is the thing worth looking at.

const act3of = (p) => p.acts.find((a) => a.act === 3) || {};

function actCard(a) {
  const head = h("div", { class: "act-head" },
    h("span", { class: "act-n" }, "Act " + a.act),
    h("span", { class: "act-day" }, a.day === 0 ? "Day 0" : "Day " + a.day),
    a.outcome ? badge(a.outcome) : h("span", { class: "badge o-neutral" }, "participant action"));

  const who = h("p", { class: "act-who" },
    h("strong", {}, a.actor.name),
    a.actor.site !== "—" ? h("span", { class: "muted" }, " · " + a.actor.site) : null,
    h("span", { class: "muted" }, " · " + a.actor.tier));

  const bits = [head, h("h3", {}, a.title), who, h("p", {}, a.narrative)];

  if (a.request) {
    bits.push(h("dl", { class: "facts" },
      h("dt", {}, "Asked for"), h("dd", {}, a.request.data_level + " · " + a.request.disease),
      h("dt", {}, "Purpose"), h("dd", {}, reasonText(a.request.purpose)),
      ...(a.eligible_donors ? [h("dt", {}, "Consented cohort"),
        h("dd", { class: "mono" }, a.eligible_donors + " participants")] : []),
      ...(a.reasons?.length ? [h("dt", {}, "Reasons"),
        h("dd", {}, a.reasons.map(reasonText).join(", "))] : [])));
  }
  if (a.withdrawal) {
    bits.push(h("dl", { class: "facts" },
      h("dt", {}, "Withdrew"), h("dd", { class: "mono" }, "Participant " + a.withdrawal.donor_id),
      h("dt", {}, "Recorded relatives"),
      h("dd", { class: "mono" }, String(a.withdrawal.recorded_relatives))));
  }
  return h("article", { class: "act o-" + (a.outcome || "neutral") }, ...bits.filter(Boolean));
}

function twoViews(a) {
  const told = a.requester_is_told || {};
  const seen = a.steward_sees || {};

  const requesterView = h("div", { class: "view-col" },
    h("h4", {}, "What ", h("em", {}, a.actor.name), " is told"),
    h("dl", { class: "facts" },
      h("dt", {}, "Action"), h("dd", {}, told.action || "—"),
      h("dt", {}, "People affected"), h("dd", { class: "mono" }, String(told.subjects_affected ?? "—")),
      h("dt", {}, "Relatives affected"), h("dd", { class: "mono" }, String(told.relatives_affected ?? "—"))),
    h("p", { class: "muted" }, told.explanation || ""));

  const releases = seen.earlier_releases_responsible || [];
  const stewardView = h("div", { class: "view-col" },
    h("h4", {}, "What a steward sees"),
    h("p", { class: "muted" }, releases.length === 1
      ? "The earlier approval that created this risk:"
      : "The earlier approvals that created this risk:"),
    h("ul", { class: "witness" },
      releases.map((ref) => h("li", {}, h("code", { class: "hash" }, ref)))),
    h("p", { class: "muted" }, "Combined with the request now being refused:"),
    h("ul", { class: "witness refused" },
      h("li", {}, h("code", { class: "hash" }, seen.this_request || "—"))),
    h("div", { class: "tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Participant"), h("th", { class: "num" }, "Genotype determined"))),
      h("tbody", {}, (seen.participants_resolved || []).map((c) =>
        h("tr", {}, h("td", { class: "mono" }, "Participant " + c.donor_id),
          h("td", { class: "num" }, pct(c.resolution, 0))))))),
    h("p", { class: "muted" },
      "Before this request the most any participant was resolved was ",
      h("span", { class: "mono" }, pct(seen.prior_max_resolution, 0)),
      "; this request would take it to ",
      h("span", { class: "mono" }, pct(seen.max_resolution, 0)), "."));

  return h("div", { class: "two-views" }, requesterView, stewardView);
}

function defenceTable(rows) {
  return h("div", { class: "tablewrap" }, h("table", {},
    h("thead", {}, h("tr", {}, h("th", {}, "Defence"), h("th", {}, "Verdict"),
      h("th", {}, "Why"))),
    h("tbody", {}, rows.map((d) => h("tr", {},
      h("td", {}, d.defence),
      h("td", {}, h("span", { class: "badge o-" + (d.verdict === "blocks" ? "deny" : "permit") },
        d.verdict)),
      h("td", { class: "muted" }, d.because))))));
}

function familySection(fam) {
  const exposed = fam.exposed_without_being_queried || [];
  return row("How the family is exposed", exposed.length + " people who were never queried",
    h("p", {}, fam.how_it_arises),
    h("div", { class: "tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Person"), h("th", {}, "Relationship"),
        h("th", { class: "num" }, "Shared DNA"), h("th", { class: "num" }, "Modelled exposure"))),
      h("tbody", {}, exposed.map((r) => h("tr", {},
        h("td", { class: "mono" }, "Participant " + r.donor_id),
        h("td", {}, r.relationship),
        h("td", { class: "num" }, pct(r.shared_dna, 0)),
        h("td", { class: "num" }, pct(r.exposure, 0))))))),
    notice("warn", fam.caveat));
}

export async function render() {
  const root = h("div", {});
  root.dataset.title = "Relational disclosure walkthrough";

  if (!state.demo) {
    root.append(h("h1", {}, "Relational disclosure walkthrough"),
      notice("warn", "This scripted walkthrough runs on a generated synthetic cohort and is disabled in the public-data research instance."));
    return root;
  }

  root.append(h("h1", {}, "Relational disclosure walkthrough"),
    h("p", { class: "lede" }, "Two credentialed research sites. Two reasonable questions, three months apart. One participant who exercised their right to withdraw. Watch what the combination does."));

  const res = await stewardApi("/demo/relational-scenario");
  if (!res.ok) {
    root.append(notice("warn", res.status === 401 || res.status === 403
      ? "This walkthrough names which participant would be identified, so it is shown to stewards only. Connect a steward key to view it."
      : errorText(res)));
    return root;
  }
  const p = res.data;
  const a3 = act3of(p);

  root.append(notice(p.blocked ? "ok" : "err", h("strong", {}, p.headline)));
  root.append(h("p", { class: "muted" }, p.sandbox.note));

  const ledger = h("div", { class: "ledger" });

  const consortiumFacts = p.consortium.sites.flatMap((s) => [h("dt", {}, s.site), h("dd", {}, s.name)]);
  consortiumFacts.push(h("dt", {}, "Shared organization"),
    h("dd", { class: "mono hash" }, p.consortium.organization_id));
  ledger.append(row("The consortium", p.consortium.sites.length + " member sites",
    h("dl", { class: "facts" }, consortiumFacts),
    h("p", { class: "muted" }, "GenomeGuard assesses accounts that share an organization as one principal, so neither site can be answered as if the other had asked nothing.")));

  ledger.append(row("The timeline", p.acts.length + " acts",
    h("div", { class: "acts" }, p.acts.map(actCard))));

  if (a3.act) {
    ledger.append(row("The refusal, from both sides", "the same decision, two audiences",
      twoViews(a3),
      h("p", { class: "muted" }, "A requester learns that the combination is unsafe and how many people it concerns. Naming them, or naming the partner site's earlier query, would hand back the identification that was just refused.")));
  }

  ledger.append(row("Why the existing defences allow it", "each verdict is the real one",
    defenceTable(p.why_existing_defences_miss_it)));

  ledger.append(familySection(p.family_exposure));

  ledger.append(row("Limits of this demonstration", "stated, not hidden",
    h("ul", { class: "limits" }, p.limits.map((l) => h("li", {}, l)))));

  root.append(ledger);
  root.append(h("p", { class: "muted" }, "Reproduce: ",
    h("code", { class: "hash", style: "display:inline-block" }, "make demo-relational"),
    " · generated ", when(new Date().toISOString())));
  return root;
}
