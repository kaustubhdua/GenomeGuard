import { stewardApi } from "../api.js";
import { h, card, kpi, row, notice, errorText, pct } from "../ui.js";

// Steward tool for building a synthetic stand-in cohort.
//
// The page has one job beyond running the generator: stop a steward reading "synthetic" as "safe".
// So utility and risk are given equal weight and sit side by side, the verdict leads rather than
// being buried under the figures, and the limits are on the page rather than behind a link. There
// is deliberately no "download" affordance on a twin that reproduced someone -- the server refuses
// those records, and the page should not imply otherwise.

const PRESETS = [
  ["marginal", "1", "Private: frequencies released under tight noise"],
  ["marginal", "1000", "Balanced: looser noise, most of the task utility"],
  ["marginal", "", "No noise: frequencies taken as they are"],
  ["blocks", "", "Blocks: keeps linkage, no formal guarantee"],
];

const GRADE_TEXT = {
  none: "No closer to the donors it was built from than to donors it never saw.",
  weak: "Slightly closer to the donors it was built from. Expected when frequencies are "
    + "untouched, since those frequencies are the training cohort's.",
  strong: "Markedly closer to the donors it was built from. Individuals are being memorised.",
  copied: "Records are byte-for-byte identical to real participants. This is not synthetic data.",
};

function verdict(r) {
  // The banner's colour has to answer "is this safe?", so it reads BOTH signals. Grading on
  // memorisation alone showed a green banner over a membership AUC of 0.87, which is the exact
  // misreading -- "synthetic, therefore fine" -- that this page exists to prevent.
  const grade = r.reidentification.memorisation;
  const auc = r.membership.auc;
  let tone = "ok";
  let headline = "No memorisation or membership signal found by these tests.";
  if (grade === "copied") {
    tone = "err";
    headline = "Do not release this twin.";
  } else if (grade === "strong") {
    tone = "err";
    headline = "Individuals are being memorised.";
  } else if (auc >= 0.7) {
    tone = "warn";
    headline = "This twin discloses who was in the cohort.";
  } else if (auc >= 0.6 || grade === "weak") {
    tone = "warn";
    headline = "Weak but measurable disclosure.";
  }
  return notice(tone,
    h("strong", {}, headline), " ", GRADE_TEXT[grade] || "",
    auc >= 0.6 ? ` Membership inference reached AUC ${auc} against a chance level of 0.5, so an `
      + "attacker holding someone's genotype can tell above chance whether they were in the source "
      + "cohort." : "");
}

function utilityCol(u) {
  return h("div", { class: "view-col" },
    h("h3", {}, "What a researcher would get"),
    h("div", { class: "kpis" },
      kpi("Task utility retained", u.task_utility_retained == null ? "n/a"
        : pct(u.task_utility_retained, 0), "of what the real cohort reaches"),
      kpi("Linkage retained", u.ld_retained == null ? "n/a" : pct(u.ld_retained, 0),
        "against a resample of the real cohort")),
    h("dl", { class: "facts" },
      h("dt", {}, "Allele frequency r"), h("dd", { class: "mono" }, u.allele_frequency_corr),
      h("dt", {}, "Allele frequency MAE"), h("dd", { class: "mono" }, u.allele_frequency_mae),
      h("dt", {}, "Population accuracy"),
      h("dd", { class: "mono" }, `${u.population_accuracy_tstr} (real cohort reaches `
        + `${u.population_accuracy_real}, chance is ${u.population_accuracy_baseline})`)),
    h("p", { class: "muted" }, "Utility is scored against what this cohort can reach at all, not "
      + "against a perfect 1.0: r² from a few hundred people is noisy enough that even a flawless "
      + "generator would score well below it."));
}

function riskCol(x, m) {
  return h("div", { class: "view-col" },
    h("h3", {}, "What it still leaks"),
    h("div", { class: "kpis" },
      kpi("Exact copies of real people", x.exact_copies, `of ${x.n_variants} variants each`,
        x.exact_copies ? "deny" : "permit"),
      kpi("Membership inference AUC", m.auc,
        m.auc_ci95_halfwidth == null ? "chance is 0.5" : `± ${m.auc_ci95_halfwidth}, chance is 0.5`,
        m.auc >= 0.7 ? "deny" : m.auc >= 0.6 ? "escalate" : "permit")),
    h("dl", { class: "facts" },
      h("dt", {}, "Distance ratio"),
      h("dd", { class: "mono" }, `${x.distance_ratio} (1.0 = no closer to the training cohort)`),
      h("dt", {}, "Median distance"),
      h("dd", { class: "mono" }, `${x.median_distance_to_training} to training, `
        + `${x.median_distance_to_holdout} to holdout, compared at n=${x.compared_at_n}`),
      h("dt", {}, "Memorisation"), h("dd", {}, x.memorisation)),
    h("p", { class: "muted" }, "Two attackers: nearest-record matching and a likelihood-ratio "
      + "membership test. A low score means these two found nothing, not that none exists."));
}

function results(r) {
  const out = h("div", {});
  out.append(verdict(r));
  if (r.records_withheld) {
    out.append(notice("err", h("strong", {}, "Records withheld. "), r.records_withheld));
  }
  out.append(row("The trade-off, for this cohort and these settings",
    `${r.source.n_training} of ${r.source.n_donors} consented donors, `
      + `${r.source.n_variants} variants`,
    h("div", { class: "two-views" }, utilityCol(r.utility), riskCol(r.reidentification,
      r.membership))));
  out.append(row("Differential privacy", "what the epsilon does and does not cover",
    h("p", {}, r.differential_privacy)));
  out.append(row("Limits", "stated, not hidden",
    h("ul", { class: "limits" }, r.limits.map((l) => h("li", {}, l)))));
  return out;
}

export async function render() {
  // render() is handed the route's match params and must return the element; it is not given a
  // root to fill.
  const root = h("div", {});
  root.append(h("h1", {}, "Synthetic genetic twin"));
  root.append(h("p", { class: "lede" },
    "Record-level requests are always downgraded to counts: genotype rows are never released. A "
    + "twin is the substitute for a researcher who needs record-level structure rather than any "
    + "particular person's genome, and it is the only route by which anything genotype-shaped "
    + "leaves GenomeGuard."));
  root.append(notice("warn",
    h("strong", {}, "A twin is not anonymous data. "),
    "It is derived from real participants and carries measured residual risk. The figures below "
    + "price a release decision; they do not make one."));

  const out = h("div", {});
  const form = h("form", { class: "stack", id: "twin-form" },
    h("label", { for: "twin-preset" }, "Generator"),
    h("select", { id: "twin-preset", name: "preset" },
      ...PRESETS.map(([mode, eps, label], i) =>
        h("option", { value: String(i), selected: i === 1 ? "" : null }, label))),
    h("label", { for: "twin-block" }, "Block size (blocks generator only)"),
    h("input", { id: "twin-block", name: "block_size", type: "number", min: "1", value: "32" }),
    h("label", { for: "twin-records" }, "Records to generate (blank = size of the cohort)"),
    h("input", { id: "twin-records", name: "n_records", type: "number", min: "1" }),
    h("div", { class: "hero-actions" },
      h("button", { class: "btn", type: "submit" }, "Build and measure"),
      h("span", { class: "fine muted" }, "Synthetic cohort · consent is checked at record level, "
        + "so donors who did not agree to individual-level use are not in it")));

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    btn.textContent = "Building…";
    out.replaceChildren(h("p", { class: "muted" }, "Generating and evaluating…"));
    const [mode, eps] = PRESETS[Number(form.preset.value)];
    const body = {
      purpose: "disease_research", mode,
      epsilon: eps === "" ? null : Number(eps),
      block_size: Number(form.block_size.value) || 32,
    };
    if (form.n_records.value) body.n_records = Number(form.n_records.value);
    try {
      // stewardApi resolves to {ok, status, data} and does not throw on an HTTP error.
      const res = await stewardApi("/twin", { method: "POST", body });
      out.replaceChildren(res.ok ? results(res.data) : notice("err", errorText(res)));
    } catch (err) {
      console.error("twin render failed", err);
      out.replaceChildren(notice("err", "The twin could not be displayed. " + String(err)));
    } finally {
      btn.disabled = false;
      btn.textContent = "Build and measure";
    }
  });

  root.append(card("Build a twin", null, form));
  root.append(out);
  root.append(h("p", { class: "muted" }, "The full privacy/utility curve across every setting, "
    + "including a positive control rigged to copy real people: ",
    h("code", { class: "hash", style: "display:inline-block" }, "make eval-twin"), "."));
  return root;
}
