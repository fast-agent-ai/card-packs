// Offline harness: runs main.js + logic.js under Node with mocked gpui-kit/gpui-base/herdr
// modules and the real python3 mock_bridge.py. Never touches a running Herdr window.
//   node tests/fixtures/session_finder_herdr/test_harness.mjs
import { execFile } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync, mkdirSync, rmSync } from "node:fs";
import { tmpdir, homedir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import assert from "node:assert/strict";

const HERE = dirname(fileURLToPath(import.meta.url));
const MOD = join(HERE, "..", "..", "..", "plugins", "session-finder", "herdr-mod", "session-finder");
const BRIDGE = join(HERE, "mock_bridge.py");
const HOME = homedir();
const dir = mkdtempSync(join(tmpdir(), "sa-harness-"));
mkdirSync(join(dir, "mocks"));
const REMOTE = "vps";
const remoteHome = join(dir, "remote fast agent home");
const remotePlugin = join(remoteHome, "plugins", "session-finder");
mkdirSync(remotePlugin, { recursive: true });
writeFileSync(join(remotePlugin, "finder_bridge.py"), readFileSync(BRIDGE));
writeFileSync(join(remotePlugin, "fixture.json"), readFileSync(join(HERE, "fixture.json")));

// ---- mocks, written as modules the copied main.js imports
writeFileSync(join(dir, "mocks", "gpui.mjs"), `
class El {
  constructor(kind) { this.kind = kind; this.calls = []; this.kids = []; this.handlers = {}; }
}
const H = new Set(["on_click","on_key_down","on_mouse_down","on_size_change"]);
const proxy = (el) => new Proxy(el, { get(t, k) {
  if (k in t) return t[k];
  if (typeof k === "symbol") return undefined;
  return (...a) => {
    if (k === "child") { if (a[0] != null && a[0] !== false) t.kids.push(a[0]); }
    else if (k === "children") { for (const c of a[0] ?? []) if (c != null && c !== false) t.kids.push(c); }
    else if (k === "id") t.idv = a[0];
    else if (k === "when") { return a[0] ? a[1](proxy(t)) : proxy(t); }
    else if (k === "hover") {}
    else if (H.has(k)) t.handlers[k] = a[a.length - 1];
    t.calls.push(k);
    return proxy(t);
  };
}});
export const div = () => proxy(new El("div"));
export const svg = (p) => { const e = proxy(new El("svg")); e.src = p; return e; };
export const v_flex = () => proxy(new El("v"));
export const h_flex = () => proxy(new El("h"));
export class View {}
export const ScrollHandle = { new: () => ({ items: [], scroll_to_item(i) { this.items.push(i); } }) };
export const InputState = { new: (o) => {
  const s = { v: o?.value ?? "", hs: {}, value() { return this.v; }, set_value(x) { this.v = x; },
    on(ev, f) { this.hs[ev] = f; return true; }, focus() {}, blur() {} };
  globalThis.__input = s; return s; } };
export const Input = { new: () => proxy(new El("input")) };
export const Popup = { new: () => proxy(new El("popup")) };
`);
writeFileSync(join(dir, "mocks", "herdr.mjs"), `
import { execFile } from "node:child_process";
const S = globalThis.__herdr;
export const exec = (cmd, args, opts) => new Promise((res, rej) => {
  S.execs.push([cmd, ...args]);
  const on = opts?.on ?? null;
  S.targets.push(on);
  if (on !== null && on !== ${JSON.stringify(REMOTE)}) return rej(new Error("unexpected machine"));
  const remoteEnv = on ? { FAST_AGENT_HOME: ${JSON.stringify(remoteHome)} } : {};
  execFile(cmd, args, { env: { ...process.env, ...remoteEnv, MOCK_FINDER_MODE: S.mode }, timeout: opts?.timeout }, (err, stdout, stderr) => {
    if (err && typeof err.code !== "number") return rej(err);
    res({ code: err ? err.code : 0, stdout, stderr });
  });
});
export const run = (n, a) => { S.runs.push([n, a]); return null; };
export const theme = () => new Proxy({}, { get: (_, k) => "#336699" });
export const settings = () => ({ zoom: 1 });
export const props = () => S.props;
export const closeOverlay = (id) => { S.closed.push(id); return null; };
export const home = () => ${JSON.stringify(HOME)};
export const checking = () => S.checking;
export const shared = (k) => S.shared[k];
export const spaces = () => S.spaces;
export const machines = () => S.machines;
export const panes = () => S.panes;
export const terminals = () => S.terminals;
export const focused = () => S.focused;
export const notify = (n) => { S.toasts.push(n); return "n1"; };
`);
const src = readFileSync(join(MOD, "main.js"), "utf8")
  .replace(/from "gpui-kit"/, 'from "./mocks/gpui.mjs"')
  .replace(/from "gpui-base"/, 'from "./mocks/gpui.mjs"')
  .replace(/from "herdr"/, 'from "./mocks/herdr.mjs"');
writeFileSync(join(dir, "main.js"), src);
for (const f of ["logic.js", "settings.js", "machine_bridge.js"]) {
  try { writeFileSync(join(dir, f), readFileSync(join(MOD, f), "utf8")); } catch {}
}

const store = new Map();
globalThis.localStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) };

const S = (globalThis.__herdr = {});
function reset(over = {}) {
  Object.assign(S, {
    mode: "", execs: [], targets: [], runs: [], closed: [], toasts: [], checking: false,
    machines: [{ name: null, layout: "ready" }, { name: REMOTE, layout: "ready" }],
    props: { overlay: "mod-session-finder", bridge: BRIDGE }, shared: {},
    spaces: [{ id: "s1", name: "card-packs", machine: null, folder: `${HOME}/source/card-packs`, active: true, tabs: [{ id: "tb1", name: "1", active: true }] },
             { id: "vps/s9", name: "srv", machine: "vps", folder: "/srv/app", active: false, tabs: [{ id: "vps/tb9", name: "1" }] }],
    panes: [{ pane: "p1", terminal: "t1", tab: "tb1", cwd: `${HOME}/source/card-packs`, title: "fast-agent", name: null, program: { name: "fast-agent" } }],
    terminals: [{ address: "t1", state: "live", status: "working" }],
    focused: { space: "s1", tab: "tb1", pane: "p1", terminal: "t1", cwd: `${HOME}/source/card-packs` },
  }, over);
}

const { default: SessionFinder } = await import(pathToFileURL(join(dir, "main.js")).href);
const tasks = [];
const mkcx = () => {
  const cx = {
    notified: 0,
    notify() { this.notified++; },
    focus_handle: () => ({ focus() {} }),
    spawn(fn) { const p = Promise.resolve().then(() => fn(cx)); tasks.push(p); return p; },
    sleep: (ms) => new Promise((r) => setTimeout(r, Math.min(ms ?? 0, 30))),
    timer: { after: (ms, f) => setTimeout(() => f(cx), 1), every() {} },
    stop_propagation() { this.stopped = true; },
  };
  return cx;
};
async function settle() {
  while (tasks.length) await Promise.all(tasks.splice(0));
}
async function open(over) {
  reset(over);
  const v = new SessionFinder();
  const cx = mkcx();
  v.init(S.props, cx);
  await settle();
  return { v, cx };
}
const key = (v, cx, k, m = {}) => v.onKey({ key: k, modifiers: { control: false, alt: false, shift: false, platform: false, ...m } }, cx);
function find(el, id) {
  if (!el || typeof el !== "object") return null;
  if (el.idv === id) return el;
  for (const k of el.kids ?? []) { const f = find(k, id); if (f) return f; }
  return null;
}
function texts(el, out = []) {
  if (typeof el === "string") out.push(el);
  else for (const k of el?.kids ?? []) texts(k, out);
  return out;
}

let n = 0;
const test = async (name, fn) => { await fn(); n++; console.log(`ok ${n} - ${name}`); };

await test("check mode starts nothing and renders skeleton", async () => {
  reset({ checking: true });
  const v = new SessionFinder(); const cx = mkcx(); v.init(S.props, cx); await settle();
  assert.equal(S.execs.length, 0);
  assert.equal(v.status, "pending");
  v.render(cx);
});

await test("first search loads, pinned live first, all via raw argv", async () => {
  const { v, cx } = await open();
  const search = S.execs.find((e) => e[2] === "search");
  assert.deepEqual(search.slice(0, 2), ["python3", BRIDGE]);
  assert.ok(search.includes("--query=") && search.includes("--limit=80") && search.includes("--scope=all"));
  assert.equal(v.items.length, 7);
  assert.equal(v.selUid, "local:fa-001");
  const tree = v.render(cx);
  assert.ok(texts(tree).includes("Session Finder"));
  assert.ok(find(tree, "sa-row-local:fa-001"));
});

await test("rows and wide/narrow previews show labeled size without false zeros", async () => {
  const { v, cx } = await open();
  let all = texts(v.render(cx));
  assert.ok(all.includes("34 turns · 212 calls"));
  assert.ok(all.includes("6 turns · ≥48 calls"));
  assert.ok(all.includes("1 turn · 52k tok"));
  assert.ok(!all.some((s) => /^0 turns/.test(s)), "missing counters are not shown as 0");
  assert.ok(all.includes("User turns") && all.includes("2,480,000"));
  v.select("local:fa-002", cx);
  assert.ok(texts(v.render(cx)).includes("≥ 48 (lower bound)"));
  v.select("local:fa-004", cx);
  all = texts(v.render(cx));
  assert.equal(all.filter((s) => s === "Unknown").length, 3);
  v.width = 500;
  all = texts(v.render(cx));
  assert.ok(all.includes("34 turns · 212 calls") && !all.includes("User turns"));
});

await test("Enter on a live session re-resolves then focuses its pane (pane.focus)", async () => {
  const { v, cx } = await open();
  S.execs.length = 0;
  v.invoke(0, cx); await settle();
  assert.ok(S.execs.some((e) => e[2] === "resolve" && e[3] === "--uid=local:fa-001"));
  assert.deepEqual(S.runs, [["pane.focus", { terminal: "t1" }]]);
  assert.deepEqual(S.closed, ["mod-session-finder"]);
});

await test("hidden live agent falls back to agent.focus", async () => {
  const { v, cx } = await open({ panes: [] });
  v.invoke(0, cx); await settle();
  assert.deepEqual(S.runs, [["agent.focus", { terminal: "t1" }]]);
});

await test("stopped session resumes as a named tab in the matching local space", async () => {
  const { v, cx } = await open();
  key(v, cx, "down"); await settle();
  assert.equal(v.selUid, "local:fa-002");
  const plan = v.plan(v.selected());
  assert.deepEqual(plan.actions.map((a) => a.id), ["tab", "background", "space"]); // focused pane is a different folder: no split
  v.invoke(0, cx); await settle();
  const [name, args] = S.runs[0];
  assert.equal(name, "tab.new");
  assert.equal(args.space, "s1");
  assert.equal(args.focus, true);
  assert.equal(args.folder, `${HOME}/source/card-packs/plugins/session-finder`);
  assert.deepEqual(args.argv, ["fast-agent", "go", "--resume", "2611301100-c3d4"]);
});

await test("ctrl-enter / alternate opens a background tab and toasts", async () => {
  const { v, cx } = await open();
  v.select("local:fa-002", cx); await settle();
  v.invoke("alternate", cx); await settle();
  assert.equal(S.runs[0][1].focus, false);
  assert.equal(S.toasts.length, 1);
});

await test("no matching local space: new local space with machine \"\"", async () => {
  const { v, cx } = await open({ spaces: [{ id: "vps/s9", name: "srv", machine: "vps", folder: `${HOME}/source/card-packs`, active: true, tabs: [] }], panes: [] });
  v.select("local:fa-002", cx); await settle();
  v.invoke(0, cx); await settle();
  assert.equal(S.runs[0][0], "space.new");
  assert.equal(S.runs[0][1].machine, "");
});

await test("split offered only when the focused local pane is in the launch folder", async () => {
  const { v, cx } = await open();
  S.panes[0].cwd = `${HOME}/source/card-packs/plugins/session-finder`;
  v.select("local:fa-002", cx); await settle();
  const plan = v.plan(v.selected());
  const split = plan.actions.find((a) => a.id === "split");
  assert.deepEqual(split.cmd, { name: "pane.split", args: { direction: "right", pane: "p1", argv: ["fast-agent", "go", "--resume", "2611301100-c3d4"] } });
  S.panes[0].terminal = "vps/t3";
  assert.ok(!v.plan(v.selected()).actions.some((a) => a.id === "split"), "never split a remote pane");
});

await test("tombstone, non-resumable and remote entries are explicit and inert", async () => {
  const { v, cx } = await open();
  for (const [uid, tone] of [["local:fa-004", "tomb"], ["local:fa-005", "warn"], ["vps:fa-006", "remote"]]) {
    v.select(uid, cx); await settle();
    const plan = v.plan(v.selected());
    assert.equal(plan.banner?.tone, tone, uid);
    assert.equal(plan.actions.length, 0, uid);
    S.runs.length = 0;
    v.invoke(0, cx); await settle();
    assert.equal(S.runs.length, 0, uid);
    v.render(cx);
  }
});

await test("recorded terminal that is gone: note + resume instead of focus", async () => {
  const { v, cx } = await open();
  v.select("local:fa-007", cx); await settle();
  const plan = v.plan(v.selected());
  assert.ok(plan.notes[0].includes("t999"));
  assert.equal(plan.actions.at(-1).id, "space");
});

await test("stale searches never land: only the newest query's results show", async () => {
  const { v, cx } = await open({});
  S.mode = "slow";
  globalThis.__input.v = "herdr"; globalThis.__input.hs.change({}, cx);
  await new Promise((r) => setTimeout(r, 300)); // the slow "herdr" search is now in flight
  assert.ok(S.execs.some((e) => e.includes("--query=herdr")));
  S.mode = "";
  globalThis.__input.v = "scanner"; globalThis.__input.hs.change({}, cx);
  await settle(); await new Promise((r) => setTimeout(r, 1700)); await settle();
  assert.deepEqual(v.items.map((i) => i.uid), ["local:fa-002"]);
  assert.equal(v.loading, false);
});

await test("closing while an action resolves runs nothing", async () => {
  const { v, cx } = await open();
  S.mode = "slow";
  v.invoke(0, cx);
  key(v, cx, "escape");
  await new Promise((r) => setTimeout(r, 1700)); await settle();
  assert.equal(S.runs.length, 0);
});

await test("bridge error and missing bridge states", async () => {
  reset(); S.mode = "error";
  let v = new SessionFinder(); let cx = mkcx(); v.init(S.props, cx); await settle();
  assert.equal(v.status, "error"); assert.equal(v.error.code, "index_locked"); v.render(cx);
  reset(); S.props.bridge = "/nonexistent/finder_bridge.py";
  v = new SessionFinder(); cx = mkcx(); v.init(S.props, cx); await settle();
  assert.equal(v.error.code, "bridge_missing"); v.render(cx);
  reset(); S.mode = "garbage";
  v = new SessionFinder(); cx = mkcx(); v.init(S.props, cx); await settle();
  assert.equal(v.error.code, "bridge_failed"); v.render(cx);
});

await test("scopes: Tab cycles, here passes --cwd, remote focus disables here without exec", async () => {
  const { v, cx } = await open();
  key(v, cx, "tab"); await settle();
  assert.equal(v.scope, "here");
  const s = S.execs.filter((e) => e[2] === "search").at(-1);
  assert.ok(s.includes(`--cwd=${HOME}/source/card-packs`) && s.includes("--scope=here"));
  key(v, cx, "tab"); await settle();
  assert.equal(v.scope, "live");
  assert.ok(v.items.every((i) => i.live));
  S.focused = { space: "vps/s9", tab: "vps/tb9", pane: null, terminal: "vps/t3", cwd: "/srv/app" };
  const before = S.execs.length;
  v.setScope("here", cx); await settle();
  assert.equal(S.execs.length, before);
  assert.equal(v.items.length, 0);
  v.render(cx);
  v.setScope("all", cx); await settle();
});

await test("empty results and narrow layout render", async () => {
  reset(); S.mode = "empty";
  const v = new SessionFinder(); const cx = mkcx(); v.init(S.props, cx); await settle();
  assert.equal(v.items.length, 0);
  v.render(cx);
  v.width = 500; S.mode = ""; v.search(cx, true); await settle();
  v.render(cx);
});

await test("remote default uses Herdr exec and focuses only the namespaced terminal", async () => {
  const { v, cx } = await open({
    focused: { space: "vps/s9", tab: "vps/tb9", pane: "vps/p9", terminal: "vps/t1", cwd: "/srv/app" },
    panes: [
      { pane: "p1", terminal: "t1", tab: "tb1" },
      { pane: "vps/p9", terminal: "vps/t1", tab: "vps/tb9" },
    ],
    terminals: [{ address: "t1", state: "live" }, { address: "vps/t1", state: "live" }],
  });
  assert.equal(v.machine, REMOTE);
  assert.ok(S.targets.includes(REMOTE));
  assert.ok(S.execs.some((call) => call[1] === "-c" && call[3] === "search"));
  assert.ok(v.items.length && v.items.every((it) => it.machine === REMOTE));
  v.invoke(0, cx);
  await settle();
  assert.deepEqual(S.runs, [["pane.focus", { terminal: "vps/t1" }]]);
});

await test("a Herdr disconnect suppresses a remote action already resolving", async () => {
  const { v, cx } = await open({
    focused: { space: "vps/s9", tab: "vps/tb9", pane: "vps/p9", terminal: "vps/t1", cwd: "/srv/app" },
  });
  assert.equal(v.machine, REMOTE);
  S.mode = "slow";
  const before = S.execs.length;
  v.invoke(0, cx);
  await new Promise((r) => setTimeout(r, 100));
  assert.ok(S.execs.slice(before).some((call) => call[3] === "resolve"));
  S.machines = [{ name: null, layout: "ready" }, { name: REMOTE, layout: "unavailable" }];
  await settle();
  assert.equal(S.runs.length, 0);
  const calls = S.execs.length;
  v.search(cx, true);
  await settle();
  assert.equal(S.execs.length, calls, "an unavailable machine is not executed or silently replaced by local");
});

await test("switching machines drops an in-flight result with the same uid", async () => {
  const { v, cx } = await open();
  S.mode = "slow";
  v.setMachine(REMOTE, cx);
  await new Promise((r) => setTimeout(r, 100));
  assert.ok(S.targets.includes(REMOTE));
  S.mode = "";
  v.setMachine(null, cx);
  await settle();
  assert.equal(v.machine, null);
  assert.equal(v.selected()?.machine, "local");
  assert.equal(v.selected()?.uid, "local:fa-001");
  assert.equal(S.runs.length, 0);
});

await test("a loading host never queries locally and resumes browsing when Herdr marks it ready", async () => {
  const { v, cx } = await open({
    focused: { space: "vps/s9", tab: "vps/tb9", pane: "vps/p9", terminal: "vps/t1", cwd: "/srv/app" },
    machines: [{ name: REMOTE, layout: "loading" }],
  });
  assert.equal(v.machine, REMOTE);
  assert.equal(v.status, "offline");
  assert.deepEqual(S.execs, []);
  v.render(cx);
  S.machines = [{ name: REMOTE, layout: "ready" }];
  v.watchMachines(cx);
  await settle();
  assert.equal(v.machine, REMOTE);
  assert.equal(v.status, "ready");
  assert.ok(S.targets.length && S.targets.every((target) => target === REMOTE));
  v.setScope("here", cx);
  await settle();
  assert.ok(S.execs.at(-1).includes("--cwd=/srv/app"));
});

rmSync(dir, { recursive: true, force: true });
console.log(`\n${n} passed`);
