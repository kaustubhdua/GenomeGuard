import { stewardApi } from "../api.js";
import { h, card, notice, errorText, pct } from "../ui.js";

// Steward tool: what could a requester already work out from what we have answered?
//
// The firewall's own page answers "was this blocked, and why". This one answers the broader
// question, across five exposure classes, and its real job is to be CHECKABLE. A steward who
// cannot see the attack path has to take the verdict on faith, which is the failure mode this
// page exists to avoid -- so every finding shows its path, its assumptions and its evidence, and
// the assumptions are on the page rather than behind a disclosure triangle.
//
// Reachable findings sort to the top and keep their colour; the unreachable ones stay visible
// rather than being filtered out, because "we looked and found nothing" is information and
// "we did not look" is not, and the two must not be confusable.

// Reuses the app's decision vocabulary: reconstructing a person, exposing a relationship or
// disclosing carrier status is the kind of thing this system refuses outright, so those read as
// "deny". Membership and inferred attributes are real but weaker, and what they warrant is a
// look rather than a refusal, so they read as "escalate" -- which is also the tone the shared
// badge actually carries a colour for.
const TONE = { identity: "deny", relationship: "deny", inherited_trait: "deny",
  membership: "escalate", undisclosed_attribute: "escalate" };

function confidenceBar(f) {
  const w = Math.max(2, Math.round(f.confidence * 100));
  return h("div", { class: "conf" }, [
    h("div", { class: "conf-track" },
      [h("div", { class: `conf-fill o-${f.reachable ? TONE[f.exposure_class] : "neutral"}`,
        style: `width:${w}%` })]),
    h("span", { class: "conf-val" }, [pct(f.confidence)]),
  ]);
}

function finding(f) {
  const tone = f.reachable ? TONE[f.exposure_class] : "neutral";
  const head = h("div", { class: "f-head" }, [
    h("span", { class: `badge o-${tone}` }, [f.reachable ? "reachable" : "not reached"]),
    h("h3", {}, [f.title]),
  ]);

  const body = [head, confidenceBar(f),
    h("p", { class: "f-basis" }, [f.confidence_basis])];

  if (f.n_subjects) {
    body.push(h("p", { class: "f-count" }, [
      `${f.n_subjects} participant${f.n_subjects === 1 ? "" : "s"} affected`,
      ...(f.subjects && f.subjects.length
        ? [h("span", { class: "f-ids" }, [` (${f.subjects.slice(0, 12).join(", ")}${
          f.subjects.length > 12 ? ", …" : ""})`])]
        : []),
    ]));
  }

  if (f.attack_path && f.attack_path.length) {
    body.push(h("h4", {}, ["How it is reached"]));
    body.push(h("ol", { class: "f-path" }, f.attack_path.map((s) => h("li", {}, [s]))));
  }

  // Always shown, reachable or not: the assumptions are the conditions under which the finding is
  // wrong, and a steward reading a verdict needs them more than they need the figures.
  body.push(h("h4", {}, ["What this assumes"]));
  body.push(h("ul", { class: "f-assume" }, f.assumptions.map((a) => h("li", {}, [a]))));

  const ev = Object.entries(f.evidence || {}).filter(([, v]) =>
    v !== null && typeof v !== "object");
  if (ev.length) {
    body.push(h("h4", {}, ["Evidence"]));
    body.push(h("dl", { class: "f-ev" }, ev.flatMap(([k, v]) => [
      h("dt", {}, [k.replace(/_/g, " ")]), h("dd", {}, [String(v)]),
    ])));
  }

  return h("article", { class: `finding tone-${tone}` }, body);
}

function results(data) {
  const reachable = data.findings.filter((f) => f.reachable);
  const order = [...data.findings].sort((a, b) =>
    (b.reachable - a.reachable) || (b.confidence - a.confidence));

  // Said carefully: an earlier draft rendered "1 of 5 exposure classes are reachable from the 0
  // releases this requester holds, including the candidate", which both disagrees in number and
  // implies the candidate is one of the zero releases it is being counted alongside.
  const held = data.history.releases_held;
  const withCand = data.history.candidate_included;
  const source = held === 0
    ? "the candidate release alone"
    : `the ${held} release${held === 1 ? "" : "s"} this requester holds`
      + (withCand ? ", together with the candidate" : "");
  const n = reachable.length;
  const total = data.findings.length;
  let summary;
  if (n) {
    // "of 5" keeps the noun plural however many are reachable; only the verb agrees with n.
    summary = notice("warn", `${n} of ${total} exposure classes `
      + `${n === 1 ? "is" : "are"} reachable from ${source}.`);
  } else if (held === 0 && !withCand) {
    summary = notice("ok", "This requester has been told nothing, so there is nothing yet to "
      + "work anything out from.");
  } else {
    summary = notice("ok", `None of the ${total} exposure classes was reached from ${source} `
      + "by the analyses written for them. That is not the same as this requester being "
      + "unable to learn anything.");
  }

  return h("div", {}, [
    summary,
    h("div", { class: "findings" }, order.map(finding)),
    card("What this does not show", null, [
      h("ul", { class: "limits" }, data.limits.map((l) => h("li", {}, [l]))),
    ]),
  ]);
}

export function render() {
  const root = h("div", {});
  const out = h("div", {});

  const rid = h("input", { type: "number", id: "sim-rid", value: "1", min: "1" });
  const ref = h("input", { type: "text", id: "sim-ref", placeholder: "candidate",
    value: "candidate" });
  const cohort = h("input", { type: "text", id: "sim-cohort",
    placeholder: "1-120 (leave blank to assess only what was already answered)" });
  const variants = h("input", { type: "text", id: "sim-variants", placeholder: "0-24" });

  const run = h("button", { class: "primary" }, ["Simulate"]);

  const form = card("Who, and what if", null, [
    // .sim-form scopes the label alignment below without touching the shared .field rows.
    h("div", { class: "field" }, [h("label", { for: "sim-rid" }, ["Requester id"]), rid]),
    h("p", { class: "hint" }, ["Assessed together with anyone who shares their organization: "
      + "colleagues can pool the answers they were each given."]),
    h("h4", {}, ["A release that has not happened yet (optional)"]),
    h("p", { class: "hint" }, ["Answers \u201Cwhat would this one further answer open up?\u201D "
      + "The candidate is never recorded \u2014 asking is not answering."]),
    h("div", { class: "field" }, [h("label", { for: "sim-ref" }, ["Reference"]), ref]),
    h("div", { class: "field" }, [h("label", { for: "sim-cohort" }, ["Cohort"]), cohort]),
    h("div", { class: "field" }, [h("label", { for: "sim-variants" }, ["Variants"]), variants]),
    run,
  ]);

  // "1-120, 300" -> [1..120, 300]. Ranges because a cohort of any realistic size is unreadable
  // written out, and a steward testing a differencing pair is typing two near-identical sets.
  const parse = (s) => s.split(",").map((p) => p.trim()).filter(Boolean).flatMap((p) => {
    const m = p.match(/^(\d+)\s*-\s*(\d+)$/);
    if (!m) return Number.isFinite(+p) ? [+p] : [];
    const [a, b] = [+m[1], +m[2]];
    return a <= b ? Array.from({ length: b - a + 1 }, (_, i) => a + i) : [];
  });

  run.addEventListener("click", async () => {
    run.disabled = true;
    out.replaceChildren(notice("info", "Resolving the row space of everything this requester "
      + "has been told\u2026"));
    const body = {};
    const c = parse(cohort.value);
    const v = parse(variants.value);
    if (c.length && v.length) {
      body.query_ref = ref.value || "candidate";
      body.cohort = c;
      body.variants = v;
    }
    // stewardApi resolves to {ok, status, data} and does not throw on an HTTP error.
    const res = await stewardApi(`/requesters/${Number(rid.value) || 1}/simulate-exposure`,
      { method: "POST", body });
    out.replaceChildren(res.ok ? results(res.data) : notice("err", errorText(res)));
    run.disabled = false;
  });

  form.classList.add("sim-form");

  root.append(
    h("h1", {}, ["Attack simulator"]),
    h("p", { class: "lede" }, ["What a requester could work out from what we have already "
      + "answered \u2014 not only whether their genotype can be reconstructed, but whether a "
      + "relationship, a carrier status, their membership of a cohort, or an attribute nobody "
      + "asked for follows from it."]),
    form, out,
  );
  return root;
}
