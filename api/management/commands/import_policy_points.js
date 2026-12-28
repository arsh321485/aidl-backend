// Run by import_policy_points.py: loads the prototype's own files and prints, as JSON, its policy points and what its
// own line(), gap(), answerOf() and WARN give for every answer.
const fs = require("fs"), path = require("path"), vm = require("vm");
const dir = process.argv[2];
const ctx = vm.createContext({ document: {}, window: {}, console });
for (const f of ["policy.js", "icons.js", "cards.js", "engine.js", "hospital-cards.js", "hospital.js"])
  vm.runInContext(fs.readFileSync(path.join(dir, f), "utf8"), ctx, { filename: f });

vm.runInContext(`
const EDITIONS = {
  final: { POINTS, FREE, WARN, SCOPE, TOOLS, LIM },
  hospital: { POINTS: HOSP.POINTS, FREE: HOSP.FREE, WARN: HOSP.WARN, SCOPE: HOSP.SCOPE, TOOLS: HOSP.TOOLS, LIM: HOSP.LIM },
};
function use(e) { ({ POINTS, FREE, WARN, SCOPE, TOOLS, LIM } = e); Q = POINTS.flatMap(p => p.q); }
const fresh = () => { S = { a: {}, x: {}, cards: {}, plan: "basic" }; seed(); };
/* one case: some answers changed from the recommended ones, and what every point then says */
function shot(a, x) {
  fresh(); Object.assign(S.a, a); Object.assign(S.x, x || {});
  const shown = Q.filter(vis);
  return { a, x: x || {}, shown: shown.map(q => q.id), lines: Object.fromEntries(shown.map(q => [q.id, line(q)])),
    gaps: shown.filter(gap).map(q => q.id), own: shown.filter(q => answerOf(q) !== "rec").map(q => q.id + ":" + answerOf(q)),
    warn: WARN.filter(w => w[1]()).map(w => w[2]) };
}
function cases() {
  const out = [shot({})], idx = q => q.opts.map((o, i) => i);
  for (const q of Q) {
    if (q.type === "r") {
      idx(q).forEach(i => out.push(shot({ [q.id]: i })));
      out.push(shot({ [q.id]: "other" }), shot({ [q.id]: "other" }, { [q.id]: " our own words " }));
    } else if (q.type === "c") {
      const rec = idx(q).filter(i => q.opts[i][2]);
      idx(q).forEach(i => { out.push(shot({ [q.id]: { on: [i] } }), shot({ [q.id]: { on: rec.filter(j => j !== i) } }));
        if (i) out.push(shot({ [q.id]: { on: [i, 0] } })); });
      out.push(shot({ [q.id]: { on: idx(q) } }), shot({ [q.id]: { on: [] } }), shot({ [q.id]: { on: [], other: true } }),
        shot({ [q.id]: { on: [], other: true } }, { [q.id]: "our own words." }), shot({ [q.id]: { on: [0], other: true } }, { [q.id]: "ours" }),
        shot({ [q.id]: { on: [0, 1], other: true } }));
      if (q.none) out.push(shot({ [q.id]: { on: [], none: true } }));
    } else if (q.type === "who") {
      for (const v of [{ n: "Tom Becker", e: "tom@brightwater.example" }, { n: "Tom Becker" }, { e: "tom@brightwater.example" }, { n: "Tom Becker", e: "tom@" }])
        out.push(shot({ [q.id]: v }));
    }
  }
  const t = TOOLS, sets = [{ [t[0]]: "conf" }, { [t[0]]: "conf", [t[1]]: "conf", [t[2]]: "int", [t[3]]: "pub", [t[4]]: "pub", [t[5]]: "pub" }, { "Research and Drafts": "int", [t[1]]: "int" },
    { "ChatGPT (Free / Plus)": "int" }, { "Claude": "conf" }, { "Claude": "pub" }, { "Otter.ai": "conf" }];
  for (const tools of sets) for (const data of [0, 1, 2, 3]) for (const pos of [0, 1, 2]) out.push(shot({ tools, data, pos }));
  for (const acc of [0, 1, 2]) for (const sign of [0, 1, 2, 3]) out.push(shot({ acc, sign }));
  for (const agent of [0, 1, 2]) for (const see of [0, 1]) out.push(shot({ agent, see }), shot({ agent, exit: { on: [2] } }), shot({ agent, what: { on: [0, 2] } }));
  return out;
}
var RESULT = {};
for (const [name, e] of Object.entries(EDITIONS)) {
  use(e);
  RESULT[name] = { points: POINTS, free: FREE, warn: WARN.map(w => [w[0], w[2]]), scope: SCOPE, tools: TOOLS, lim: LIM, cases: cases(),
    rows: null };
  const texts = [...new Set(RESULT[name].cases.flatMap(c => Object.values(c.lines)).filter(Boolean))];
  RESULT[name].rows = texts.map(t => [t, rowsOf(t), rowsOf(t).map(signOf)]);
}
`, ctx);
process.stdout.write(vm.runInContext("JSON.stringify(RESULT)", ctx));
