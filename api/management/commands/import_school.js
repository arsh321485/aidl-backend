// Run by import_school.py: loads the prototype's own files and prints, as JSON, the school edition: its cards, jobs,
// words, drawings and policy points, and what the prototype's own yearS(), line(), gap() and WARN give.
const fs = require("fs"), path = require("path"), vm = require("vm");
const dir = process.argv[2];
const el = new Proxy(function () {}, { get: (t, k) => k === Symbol.toPrimitive ? () => "" : el, apply: () => el, set: () => true });
const ctx = vm.createContext({ document: el, window: el, localStorage: el, navigator: el, console, setTimeout() {}, DIR: [] });
const run = (src, name) => vm.runInContext(src, ctx, { filename: name });
run("var LIB=[],TOPICS=[],PACK={default:[],basic:[]},HOSP={},sgIds=()=>[],OUT;", "stubs");
for (const f of ["policy.js", "icons.js", "engine.js", "school-cards.js", "school-cards2.js", "school.js", "sector.js"])
  run(fs.readFileSync(path.join(dir, f), "utf8"), f);
run(`
setSector("school"); S = blank();
const fresh = () => { S.a = {}; S.x = {}; S.tage = {}; seed(); };
function shot(a, x, tage) {
  fresh(); S.tage = tage || {}; Object.assign(S.a, a); Object.assign(S.x, x || {});
  const shown = Q.filter(vis);
  return { a, x: x || {}, tage: tage || {}, lines: Object.fromEntries(shown.map(q => [q.id, line(q)])), gaps: shown.filter(gap).map(q => q.id), own: [],
    warn: WARN.filter(w => w[1]()).map(w => w[2]) };
}
function cases() {
  const out = [shot({})], idx = q => q.opts.map((o, i) => i);
  for (const q of Q) {
    if (q.type === "r") { idx(q).forEach(i => out.push(shot({ [q.id]: i }))); out.push(shot({ [q.id]: "other" }, { [q.id]: " our own words " })); }
    if (q.type === "c") {
      idx(q).forEach(i => out.push(shot({ [q.id]: { on: [i] } })));
      out.push(shot({ [q.id]: { on: idx(q) } }), shot({ [q.id]: { on: [] } }), shot({ [q.id]: { on: [0], other: true } }, { [q.id]: "ours" }));
      if (q.none) out.push(shot({ [q.id]: { on: [], none: true } }));
    }
    if (q.type === "who") for (const v of [{ n: "Tom Becker", e: "tom@school.example" }, { n: "Tom Becker" }]) out.push(shot({ [q.id]: v }));
    if (q.type === "lead") for (const v of [{ n: "Adam Ferrari", place: "Room 12", ph: "ext. 204" }, { n: "Adam Ferrari" },
      { n: "Adam Ferrari", ph: "204", n2: "Amara Adler", place2: "Office" }]) out.push(shot({ [q.id]: v }));
  }
  const t = TOOLS.filter(n => n !== "Claude" && n !== "Otter.ai" && !n.startsWith("ChatGPT (Free"));
  for (const tools of [{ [t[0]]: "conf", [t[1]]: "int", [t[2]]: "pub", [t[3]]: "pub" }, { "Claude": "conf" }, { "Otter.ai": "int" }, { "Claude": "pub" }])
    for (const data of [0, 1, 2, 3]) for (const pos of [0, 1, 2]) out.push(shot({ tools, data, pos }));
  const three = { [t[0]]: "conf", [t[1]]: "pub", [t[2]]: "pub" };
  for (const tage of [{ [t[0]]: "13" }, { [t[0]]: "13", [t[2]]: "18" }, { [t[1]]: "18" }]) for (const data of [0, 1]) for (const age of [0, 1])
    out.push(shot({ tools: three, data, age }, {}, tage));
  for (const acc of [0, 1, 2]) for (const sign of [0, 1, 2]) out.push(shot({ acc, sign }));
  return out;
}
const P = SCHOOL, CASES = cases();
fresh();
OUT = { cards: SLIB, topics: STOPICS, icons: SICON, default: P.PACK.default,
  staff: { groups: P.staff.groups, all: P.staff.all, jobs: P.staff.jobs, roles: P.staff.roles },
  slim: P.slim, skip: P.skip, cover: COVER, shifts: P.shifts, times: P.times, depts: P.depts,
  shift_of: Object.fromEntries(P.staff.jobs.map(j => [j[0], P.shiftFor(0, j)])),
  words: { lights: P.LIGHTS, icons: P.LICON, signal: P.tl, rules: P.HC, remember: P.HCdo, what: P.what, safe: P.safe,
    quiz: P.quiz, plan: PLANS.school.pts },
  drawings: { signs: SIGNS, bus: BUS },
  years: Object.fromEntries(["", ...P.staff.jobs.map(j => j[0])].map(j => [j, yearS(j ? { job: j } : {})])),
  policy: { points: POINTS, free: FREE, warn: WARN.map(w => [w[0], w[2]]), scope: SCOPE, tools: TOOLS, lim: LIM, cases: CASES } };
`, "export");
process.stdout.write(run("JSON.stringify(OUT)", "out"));
