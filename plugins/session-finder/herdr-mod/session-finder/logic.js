// Session Finder: pure logic (no host imports), so it can be tested outside Herdr.
// Bridge protocol, item normalization, grouping, time formatting and action planning.

export const SCOPES = [
  { id: "all", label: "All", hint: "Every indexed session" },
  { id: "here", label: "Here", hint: "Sessions in the focused folder" },
  { id: "live", label: "Live", hint: "Sessions running in a terminal now" },
];

export const SEARCH_LIMIT = 80;

// ---------------------------------------------------------------- bridge

export function defaultBridgePath(home) {
  return `${String(home ?? "").replace(/\/+$/, "")}/.fast-agent/plugins/session-finder/finder_bridge.py`;
}

/** Raw argv for `python3 <bridge> search …` (never a shell string). */
export function searchArgs(bridge, query, scope, cwd) {
  const args = [bridge, "search", `--query=${query ?? ""}`, `--limit=${SEARCH_LIMIT}`, `--scope=${scope || "all"}`];
  if (cwd) args.push(`--cwd=${cwd}`);
  return args;
}

export function resolveArgs(bridge, uid) {
  return [bridge, "resolve", `--uid=${uid}`];
}

function lastJson(text) {
  const s = String(text ?? "").trim();
  if (!s) return undefined;
  try {
    return JSON.parse(s);
  } catch {}
  // Tolerate stray log lines before the payload: take the last line that parses.
  const lines = s.split(/\r?\n/).filter((l) => l.trim());
  for (let i = lines.length - 1; i >= 0; i--) {
    try {
      return JSON.parse(lines[i]);
    } catch {}
  }
  return undefined;
}

function tail(text, n = 3) {
  return String(text ?? "").trim().split(/\r?\n/).filter(Boolean).slice(-n).join("\n");
}

/** Turns an exec result (or rejection) into {ok, data} | {ok: false, error: {code, message}}. */
export function parseBridge(result, thrown) {
  if (thrown) {
    const msg = String(thrown?.message ?? thrown);
    const missingPython = /not found|no such file|cannot start|failed to start|spawn/i.test(msg);
    return { ok: false, error: { code: missingPython ? "python_unavailable" : "exec_failed", message: msg } };
  }
  const data = lastJson(result?.stdout);
  if (data && typeof data === "object" && data.error) {
    const e = data.error;
    return { ok: false, error: { code: String(e.code ?? "bridge_error"), message: String(e.message ?? "The bridge reported an error.") } };
  }
  if (result?.code !== 0) {
    const err = tail(result?.stderr) || tail(result?.stdout);
    if (/can't open file|No such file or directory/i.test(err) && /finder_bridge/i.test(err)) {
      return { ok: false, error: { code: "bridge_missing", message: err } };
    }
    return { ok: false, error: { code: "bridge_failed", message: err || `The bridge exited with status ${result?.code}.` } };
  }
  if (!data || typeof data !== "object") {
    return { ok: false, error: { code: "bad_output", message: "The bridge didn't print JSON." } };
  }
  if (data.version !== 1) {
    return { ok: false, error: { code: "bad_version", message: `Unsupported bridge protocol version ${JSON.stringify(data.version)} (expected 1).` } };
  }
  return { ok: true, data };
}

// ---------------------------------------------------------------- items

const str = (v) => (typeof v === "string" ? v : v == null ? "" : String(v));

function normLive(v) {
  if (!v) return null;
  if (typeof v === "string") return { terminal: v, pane: null, where: "", status: "" };
  if (typeof v !== "object") return null;
  const terminal = str(v.terminal_id ?? v.terminal ?? v.address ?? v.id);
  if (!terminal) return null;
  return { terminal, pane: v.pane_id ?? v.pane ?? null, where: str(v.where), status: str(v.status) };
}

const count = (v) => (Number.isInteger(v) && v >= 0 ? v : null);

export function normalizeItem(raw) {
  const r = raw && typeof raw === "object" ? raw : {};
  const ms = Number(r.last_activity_ms);
  return {
    uid: str(r.uid),
    id: str(r.id),
    title: str(r.title).trim(),
    cwd: str(r.cwd),
    workspace: str(r.workspace),
    // The repo/workspace folder (absolute); older bridges only sent `workspace`.
    workspace_root: str(r.workspace_root) || (str(r.workspace).startsWith("/") ? str(r.workspace) : ""),
    machine: str(r.machine),
    model: str(r.model),
    last_activity_ms: Number.isFinite(ms) && ms > 0 ? ms : 0,
    pinned: Boolean(r.pinned),
    state: str(r.state) || "present",
    kind: str(r.kind) || "human",
    resumable: r.resumable !== false,
    summary: str(r.summary).trim(),
    snippet: str(r.snippet).trim(),
    live: normLive(r.live_terminal),
    // Size/effort counters; null when the bridge didn't report them (never a false 0).
    turns: count(r.user_turns),
    tools: count(r.indexed_tool_calls),
    toolsLowerBound: r.indexed_tool_calls_lower_bound === true,
    // The index uses zero when a session has no recorded usage summary.
    tokens: r.total_tokens > 0 ? count(r.total_tokens) : null,
  };
}

export function normalizeItems(data) {
  const list = Array.isArray(data?.items) ? data.items : [];
  const seen = new Set();
  const out = [];
  for (const raw of list) {
    const it = normalizeItem(raw);
    if (!it.uid || seen.has(it.uid)) continue;
    seen.add(it.uid);
    out.push(it);
  }
  return out;
}

export const isTombstone = (it) => it.state === "pruned" || it.state === "tombstone" || it.state === "deleted";

export function displayTitle(it) {
  return it.title || (it.summary ? it.summary.split("\n")[0] : "") || `Session ${it.id || it.uid}`;
}

// ---------------------------------------------------------------- size & effort

/** 950 · 1.2k · 34k · 1.2M · 12M */
export function compactNumber(n) {
  if (n < 1000) return String(n);
  const [v, u] = n < 1e6 ? [n / 1e3, "k"] : [n / 1e6, "M"];
  return `${v < 10 ? (Math.floor(v * 10) / 10).toString() : Math.floor(v)}${u}`;
}

/** 1234567 -> "1,234,567" (no Intl dependency in the host runtime). */
export function groupedNumber(n) {
  return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/**
 * Compact size of a session for list rows: turns plus tool calls (or tokens when tool
 * calls are unknown). `effort` is "small" | "heavy" | "" for emphasis only; numbers stay labeled.
 */
export function sizeSummary(it) {
  const parts = [];
  if (it.turns != null) parts.push(plural(it.turns, "turn"));
  if (it.tools != null) parts.push(`${it.toolsLowerBound ? "≥" : ""}${compactNumber(it.tools)} call${it.tools === 1 && !it.toolsLowerBound ? "" : "s"}`);
  else if (it.tokens != null) parts.push(`${compactNumber(it.tokens)} tok`);
  if (!parts.length) return null;
  const heavy = (it.turns ?? 0) >= 20 || (it.tools ?? 0) >= 50 || (it.tokens ?? 0) >= 1e6;
  const small = !heavy && it.turns != null && it.turns <= 2 && (it.tools ?? 0) <= 5;
  return { text: parts.join(" · "), effort: heavy ? "heavy" : small ? "small" : "" };
}

/** Labeled preview details; missing counters read "Unknown", never 0. */
export function sizeDetails(it) {
  const unknown = "Unknown";
  return [
    ["User turns", it.turns == null ? unknown : groupedNumber(it.turns)],
    ["Tool calls", it.tools == null ? unknown : `${it.toolsLowerBound ? "≥ " : ""}${groupedNumber(it.tools)}${it.toolsLowerBound ? " (lower bound)" : ""}`],
    ["Tokens used", it.tokens == null ? unknown : groupedNumber(it.tokens)],
  ];
}

// ---------------------------------------------------------------- paths & machines

export function normPath(p) {
  const s = str(p);
  if (s.length > 1) return s.replace(/\/+$/, "");
  return s;
}

export function isWithin(child, parent) {
  const c = normPath(child);
  const p = normPath(parent);
  if (!c || !p) return false;
  if (c === p) return true;
  return c.startsWith(p === "/" ? "/" : `${p}/`);
}

export function tildify(p, home) {
  const s = str(p);
  const h = normPath(home);
  if (h && (s === h || s.startsWith(`${h}/`))) return `~${s.slice(h.length)}`;
  return s;
}

export function baseName(p) {
  const s = normPath(p);
  if (!s) return "";
  const parts = s.split("/").filter(Boolean);
  return parts[parts.length - 1] ?? s;
}

const LOCAL_NAMES = new Set(["", "local", "localhost", "this", "here", "this computer"]);

/** True when a session's recorded machine is this computer. */
export function isLocalMachine(machine, hostnames = []) {
  const m = str(machine).trim().toLowerCase();
  if (LOCAL_NAMES.has(m)) return true;
  return hostnames.some((h) => {
    const x = str(h).trim().toLowerCase();
    return x && (x === m || x.split(".")[0] === m.split(".")[0]);
  });
}

/** Local (null/undefined) is always ready; any remote requires an exact Herdr alias with layout === "ready". */
export function isMachineReady(sourceMachine, machines) {
  if (sourceMachine === null || sourceMachine === undefined) return true;
  if (typeof sourceMachine !== "string" || !sourceMachine) return false;
  if (sourceMachine.trim() !== sourceMachine || sourceMachine.includes("/")) return false;
  if (!Array.isArray(machines)) return false;
  return machines.some(
    (m) => m && typeof m === "object" && m.name === sourceMachine && m.layout === "ready",
  );
}

/** The Herdr machine alias of the focused space, or null for local (or when no space is focused). */
export function focusedMachine(env) {
  const spaceId = env?.focused?.space;
  if (!spaceId) return null;
  const space = (env?.spaces ?? []).find((s) => s.id === spaceId);
  if (typeof space?.machine === "string" && space.machine) return space.machine;
  // Herdr can still report a focused address as its remote layout is going away.
  // Do not reinterpret that focus as local just because its space is absent.
  const slash = typeof spaceId === "string" ? spaceId.indexOf("/") : -1;
  return slash > 0 ? spaceId.slice(0, slash) : null;
}

function sourceOf(env) {
  return env?.sourceMachine === undefined ? null : env.sourceMachine;
}

function itemMatchesSource(it, source) {
  if (source === null) return it.machine === "local" || it.machine === "";
  return typeof source === "string" && source.length > 0 && it.machine === source;
}

function spaceMatchesSource(space, source) {
  if (!space) return false;
  if (source === null) return !space.machine;
  return typeof source === "string" && source.length > 0 && space.machine === source;
}

function namespacedId(raw, source) {
  const id = str(raw);
  if (!id) return null;
  if (source === null) return id.includes("/") ? null : id;
  if (typeof source !== "string" || !source) return null;
  if (id.includes("/")) {
    return id.startsWith(`${source}/`) && id.length > source.length + 1 && !id.slice(source.length + 1).includes("/")
      ? id
      : null;
  }
  return `${source}/${id}`;
}

function terminalMatchesSource(terminal, source) {
  if (typeof terminal !== "string" || !terminal) return false;
  if (source === null) return !terminal.includes("/");
  return typeof source === "string" && source.length > 0
    && terminal.startsWith(`${source}/`)
    && terminal.length > source.length + 1
    && !terminal.slice(source.length + 1).includes("/");
}

// ---------------------------------------------------------------- time

const DAY = 86400000;

function startOfDay(ms) {
  const d = new Date(ms);
  d.setHours(0, 0, 0, 0);
  return d.getTime();
}

export function relTime(ms, now = Date.now()) {
  if (!ms) return "—";
  const s = Math.max(0, Math.round((now - ms) / 1000));
  if (s < 45) return "now";
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h`;
  const d = Math.round(h / 24);
  if (d < 14) return `${d}d`;
  if (d < 60) return `${Math.round(d / 7)}w`;
  if (d < 365) return `${Math.round(d / 30)}mo`;
  return `${Math.round(d / 365)}y`;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const pad = (n) => String(n).padStart(2, "0");

export function absTime(ms, now = Date.now()) {
  if (!ms) return "unknown";
  const d = new Date(ms);
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const today = startOfDay(now);
  if (ms >= today) return `Today ${hm}`;
  if (ms >= today - DAY) return `Yesterday ${hm}`;
  const sameYear = d.getFullYear() === new Date(now).getFullYear();
  return `${d.getDate()} ${MONTHS[d.getMonth()]}${sameYear ? "" : ` ${d.getFullYear()}`} · ${hm}`;
}

export function dayBucket(ms, now = Date.now()) {
  if (!ms) return "Undated";
  const today = startOfDay(now);
  if (ms >= today) return "Today";
  if (ms >= today - DAY) return "Yesterday";
  if (ms >= today - 6 * DAY) return "This week";
  if (ms >= today - 30 * DAY) return "This month";
  return "Earlier";
}

/** List rows: section heads then items. Recency browsing groups by day; a query keeps rank order. */
export function groupRows(items, query, now = Date.now()) {
  const rows = [];
  if (!items.length) return rows;
  if (str(query).trim()) {
    rows.push({ type: "head", label: "Best matches", count: items.length });
    items.forEach((_, i) => rows.push({ type: "item", index: i }));
    return rows;
  }
  const pinned = items.map((it, i) => [it, i]).filter(([it]) => it.pinned);
  const rest = items.map((it, i) => [it, i]).filter(([it]) => !it.pinned);
  if (pinned.length) {
    rows.push({ type: "head", label: "Pinned", count: pinned.length });
    pinned.forEach(([, i]) => rows.push({ type: "item", index: i }));
  }
  let last = null;
  for (const [it, i] of rest) {
    const b = dayBucket(it.last_activity_ms, now);
    if (b !== last) {
      rows.push({ type: "head", label: b, count: rest.filter(([x]) => dayBucket(x.last_activity_ms, now) === b).length });
      last = b;
    }
    rows.push({ type: "item", index: i });
  }
  return rows;
}

// ---------------------------------------------------------------- action planning

/** env: { spaces, panes, terminals, focused, home, sourceMachine, machines } (Herdr's live data). */
export function liveTarget(it, env = {}) {
  if (!it?.live) return null;
  const source = sourceOf(env);
  if (!isMachineReady(source, env?.machines)) return null;
  if (!itemMatchesSource(it, source)) return null;
  const address = namespacedId(it.live.terminal, source);
  if (!address) return null;
  const terms = env?.terminals ?? [];
  const t = terms.find((x) => x.address === address);
  if (!t || (t.state && t.state !== "live")) return null;
  const candidatePane = (env?.panes ?? []).find((p) => p.terminal === address) ?? null;
  const rawSpace = candidatePane ? (env?.spaces ?? []).find((s) => s.tabs?.some((tb) => tb.id === candidatePane.tab)) : null;
  const pane = candidatePane && (!rawSpace || spaceMatchesSource(rawSpace, source)) ? candidatePane : null;
  const space = pane ? rawSpace : null;
  const tab = space ? space.tabs.find((tb) => tb.id === pane.tab) : null;
  return { address, pane, space, tab, status: t.status ?? it.live.status ?? "" };
}

/** The space on the selected source machine best matching a folder: a pane already there, else the same workspace/repo. */
export function findSpace(cwd, workspace, env = {}) {
  const source = sourceOf(env);
  if (!isMachineReady(source, env?.machines)) return null;
  const target = normPath(cwd);
  if (!target) return null;
  const home = source === null ? normPath(env?.home) : "";
  const ws = normPath(workspace);
  const wsUseful = ws && ws.startsWith("/") && ws !== home && ws !== "/";
  const panes = env?.panes ?? [];
  let best = null;
  for (const s of env?.spaces ?? []) {
    if (!spaceMatchesSource(s, source)) continue;
    const spaceId = namespacedId(s.id, source);
    if (!spaceId) continue;
    const tabIds = new Set((s.tabs ?? []).map((t) => t.id));
    const folders = panes
      .filter((p) => tabIds.has(p.tab) && p.cwd && terminalMatchesSource(p.terminal, source))
      .map((p) => normPath(p.cwd));
    if (s.folder) folders.push(normPath(s.folder));
    let score = 0;
    for (const f of folders) {
      if (!f) continue;
      if (f === target) score = Math.max(score, 3);
      else if (wsUseful && isWithin(f, ws) && isWithin(target, ws)) score = Math.max(score, 2);
    }
    if (!score) continue;
    const rank = score * 10 + (s.active ? 1 : 0);
    if (!best || rank > best.rank) best = { space: s, spaceId, score, rank };
  }
  return best ? { space: best.space, spaceId: best.spaceId, exact: best.score === 3 } : null;
}

/** The local space best matching a folder: a pane already there, else the same workspace/repo. */
export function findLocalSpace(cwd, workspace, env = {}) {
  return findSpace(cwd, workspace, { ...env, sourceMachine: null });
}

export function tabName(it) {
  const t = displayTitle(it).replace(/\s+/g, " ").trim();
  return t.length > 32 ? `${t.slice(0, 31).trimEnd()}…` : t;
}

function validLaunch(l) {
  if (!l || typeof l !== "object") return null;
  if (!Array.isArray(l.argv) || !l.argv.length || !l.argv.every((a) => typeof a === "string")) return null;
  const cwd = normPath(l.cwd);
  if (!cwd || !cwd.startsWith("/")) return null;
  return { argv: l.argv.slice(), cwd, command: str(l.command) };
}

/**
 * What can be done with a session. `resolved` is the bridge's resolve payload, undefined while
 * unknown. Returns { banner, actions, notes, pending, launch, live }.
 * Each action: { id, label, detail, icon, cmd: {name, args}, toast? }. actions[0] is primary.
 */
export function planActions(item, resolved, env = {}) {
  const it = resolved?.item ? normalizeItem(resolved.item) : item;
  const out = { banner: null, actions: [], notes: [], pending: false, launch: null, live: null, item: it };
  if (isTombstone(it)) {
    out.banner = { tone: "tomb", title: "Pruned session", detail: "Only its index entry remains: the transcript was removed, so there is nothing to resume." };
    return out;
  }
  const source = sourceOf(env);
  if (!isMachineReady(source, env?.machines)) {
    const label = typeof source === "string" && source ? source : "Selected machine";
    out.banner = {
      tone: "remote",
      title: `${label} is not ready`,
      detail: "Reconnect this machine in Herdr before opening or resuming its sessions.",
    };
    return out;
  }
  if (!itemMatchesSource(it, source)) {
    if (source === null) {
      out.banner = {
        tone: "remote",
        title: `Recorded on ${it.machine}`,
        detail: "Its folder lives on that machine. Resume it from a space there; Herdr won't run a remote path on this computer.",
      };
    } else {
      const where = it.machine || "another machine";
      out.banner = {
        tone: "remote",
        title: `Recorded on ${where}`,
        detail: `This session does not belong to ${source}. Switch to its machine in Session Finder to open or resume it.`,
      };
    }
    return out;
  }
  const live = liveTarget(it, env);
  if (live) {
    out.live = live;
    const where = live.space ? `${live.space.name} › ${live.tab?.name ?? "tab"}` : "running without a pane";
    out.actions.push({
      id: "focus",
      label: live.pane ? "Focus live terminal" : "Show live agent",
      detail: `${live.address} · ${where}`,
      icon: "terminal",
      cmd: live.pane ? { name: "pane.focus", args: { terminal: live.address } } : { name: "agent.focus", args: { terminal: live.address } },
    });
    return out;
  }
  if (it.live) {
    const lastTerm = namespacedId(it.live.terminal, source) ?? it.live.terminal;
    out.notes.push(`Last seen in ${lastTerm}, which is no longer running.`);
  }
  if (!it.resumable) {
    out.banner = { tone: "warn", title: "Not resumable", detail: resolved?.reason || "The index marks this session as not resumable (empty, a test run, or missing its history)." };
    return out;
  }
  if (resolved === undefined) {
    out.pending = true;
    return out;
  }
  if (resolved === null || resolved.error) {
    out.banner = { tone: "error", title: "Couldn't check this session", detail: resolved?.error?.message ?? "The bridge gave no answer." };
    return out;
  }
  const launch = validLaunch(resolved.launch);
  if (!launch) {
    out.banner = { tone: "warn", title: "No way to resume", detail: resolved.reason || "The bridge offered no command to resume this session." };
    return out;
  }
  out.launch = launch;
  const name = tabName(it);
  const workspaceRoot = it.workspace_root;
  const whereLabel = source === null ? "this computer" : source;
  const match = findSpace(launch.cwd, workspaceRoot, env);
  if (match) {
    const s = match.space;
    out.actions.push({
      id: "tab",
      label: `Resume in new tab in ${s.name}`,
      detail: match.exact ? `Same folder, ${whereLabel}` : `Same workspace, ${whereLabel}`,
      icon: "plus",
      cmd: { name: "tab.new", args: { name, space: match.spaceId, folder: launch.cwd, argv: launch.argv, focus: true } },
    });
    out.actions.push({
      id: "background",
      label: "Resume in background tab",
      detail: `Last tab of ${s.name}; you stay where you are`,
      icon: "layers",
      cmd: { name: "tab.new", args: { name, space: match.spaceId, folder: launch.cwd, argv: launch.argv, focus: false } },
      toast: { title: "Resuming in the background", body: `${name} → ${s.name}` },
    });
  }
  const split = splitTarget(launch, env);
  if (split) {
    out.actions.push({
      id: "split",
      label: "Split beside focused pane",
      detail: `Right of ${split.label} (same folder)`,
      icon: "panel-right",
      cmd: { name: "pane.split", args: { direction: "right", pane: split.pane, argv: launch.argv } },
    });
  }
  out.actions.push({
    id: "space",
    label: `Resume in a new space on ${whereLabel}`,
    detail: source === null ? tildify(launch.cwd, env?.home) : launch.cwd,
    icon: "folder-plus",
    cmd: { name: "space.new", args: {
      name: baseName(workspaceRoot) || baseName(launch.cwd) || "Session Finder",
      folder: launch.cwd, tab: name, argv: launch.argv, machine: source === null ? "" : source,
    } },
  });
  return out;
}

/** The focused pane, only when browsing locally and it's a local terminal already in the launch folder. */
export function splitTarget(launch, env = {}) {
  if (sourceOf(env) !== null) return null;
  const f = env?.focused;
  if (!f?.pane) return null;
  const p = (env?.panes ?? []).find((x) => x.pane === f.pane);
  if (!p?.terminal || p.terminal.includes("/")) return null;
  const space = (env?.spaces ?? []).find((s) => s.tabs?.some((t) => t.id === p.tab));
  if (!space || space.machine) return null;
  if (normPath(p.cwd) !== normPath(launch.cwd)) return null;
  return { pane: p.pane, label: p.name || p.program?.name || p.title || p.terminal };
}

/** The folder "here" means: the focused terminal's, when focused space and selected source match and are ready. */
export function hereFolder(env = {}) {
  const source = sourceOf(env);
  if (!isMachineReady(source, env?.machines)) {
    const label = typeof source === "string" && source ? source : "Selected machine";
    return { cwd: null, reason: `${label} is not ready in Herdr` };
  }
  const f = env?.focused;
  const space = (env?.spaces ?? []).find((s) => s.id === f?.space);
  const focused = focusedMachine(env);
  if (source === null) {
    if (focused !== null) return { cwd: null, reason: `The focused space is on ${focused}` };
  } else {
    if (!space && focused === source) return { cwd: null, reason: "No focused folder" };
    if (!space || focused !== source) {
      return {
        cwd: null,
        reason: focused ? `The focused space is on ${focused}, not ${source}` : `The focused space is on this computer, not ${source}`,
      };
    }
  }
  if (f?.terminal && !terminalMatchesSource(f.terminal, source)) {
    return { cwd: null, reason: "The focused terminal belongs to another Herdr machine" };
  }
  const cwd = normPath(f?.cwd) || normPath(space?.folder);
  if (!cwd) return { cwd: null, reason: "No focused folder" };
  return { cwd, reason: null };
}
