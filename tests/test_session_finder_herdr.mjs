// Pure routing and bridge protocol checks; no Herdr window or user history needed.
import { strict as assert } from "node:assert";
import { test } from "node:test";

import {
  focusedMachine, hereFolder, isMachineReady, liveTarget,
  normalizeItem, parseBridge, planActions, resolveArgs, searchArgs, sizeDetails, sizeSummary,
} from "../plugins/session-finder/herdr-mod/session-finder/logic.js";

const cwd = "/home/dev/source/finder/notes and 'quotes' ";
const argv = ["/home/dev/.local/bin/fast-agent", "go", "--resume", "sess-1"];
const launch = { cwd, argv, command: "human-readable only" };
const raw = {
  uid: "local:one:sess-1",
  id: "sess-1",
  title: "Resume the Finder notes",
  machine: "local",
  cwd,
  workspace: "finder",
  workspace_root: "/home/dev/source/finder",
};
const resolve = (item = raw, spec = launch) => ({ version: 1, item, launch: spec });
const spaces = [
  { id: "generic", name: "All source", machine: null, active: true, folder: "/home/dev/source" },
  { id: "remote", name: "Wrong machine", machine: "vps", folder: cwd },
  { id: "project", name: "Finder project", machine: null, folder: "/home/dev/source/finder/other", tabs: [] },
];

test("raw bridge argv treats leading hyphens and paths as data", () => {
  assert.deepEqual(searchArgs("/path with spaces/finder_bridge.py", "-bad ; echo", "here", cwd), [
    "/path with spaces/finder_bridge.py", "search", "--query=-bad ; echo",
    "--limit=80", "--scope=here", "--cwd=" + cwd,
  ]);
  assert.deepEqual(resolveArgs("/bridge.py", "-unique uid"), ["/bridge.py", "resolve", "--uid=-unique uid"]);
  assert.deepEqual(parseBridge({ code: 2, stdout: '{"version":1,"error":{"code":"index_unavailable","message":"missing"}}' }), {
    ok: false, error: { code: "index_unavailable", message: "missing" },
  });
  assert.equal(parseBridge({ code: 0, stdout: '{"version":2}' }).error.code, "bad_version");
});

test("resume uses a local project space and leaves the background-tab option unfocused", () => {
  const plan = planActions(normalizeItem(raw), resolve(), { home: "/home/dev", spaces });
  assert.equal(plan.actions[0].cmd.name, "tab.new");
  assert.equal(plan.actions[0].cmd.args.space, "project");
  assert.equal(plan.actions[0].cmd.args.folder, cwd);
  assert.deepEqual(plan.actions[0].cmd.args.argv, argv);
  assert.equal(plan.actions.find((a) => a.id === "background").cmd.args.focus, false);
});

test("no matching project means a new, explicitly local named space", () => {
  const plan = planActions(normalizeItem(raw), resolve(), { home: "/home/dev", spaces: spaces.slice(0, 2) });
  assert.equal(plan.actions[0].cmd.name, "space.new");
  assert.equal(plan.actions[0].cmd.args.machine, "");
  assert.ok(plan.actions[0].cmd.args.name);
});

test("a live match focuses its pane and will not spawn another terminal", () => {
  const live = { ...raw, live_terminal: { terminal_id: "t1", status: "idle" } };
  const env = { spaces, terminals: [{ address: "t1", state: "live" }], panes: [{ pane: "p1", terminal: "t1" }] };
  const plan = planActions(normalizeItem(live), resolve(live, null), env);
  assert.deepEqual(plan.actions.map((a) => a.cmd), [{ name: "pane.focus", args: { terminal: "t1" } }]);
});

test("remote and pruned cards are not launchable", () => {
  for (const item of [{ ...raw, machine: "vps" }, { ...raw, state: "pruned" }]) {
    assert.equal(planActions(normalizeItem(item), resolve(item), { spaces }).actions.length, 0);
  }
});

// ---------------------------------------------------------------- machine readiness & Here

test("isMachineReady allows local null/undefined and requires exact ready remote", () => {
  const machines = [
    { name: null, layout: "ready" },
    { name: "workstation-remote", layout: "ready" },
    { name: "lab-box", layout: "connecting" },
    { name: "offline-box", layout: "unavailable" },
    { name: "", layout: "ready" },
    { name: "a/b", layout: "ready" },
  ];
  assert.equal(isMachineReady(null, undefined), true);
  assert.equal(isMachineReady(undefined, []), true);
  assert.equal(isMachineReady("workstation-remote", machines), true);
  assert.equal(isMachineReady("lab-box", machines), false);
  assert.equal(isMachineReady("offline-box", machines), false);
  assert.equal(isMachineReady("unknown-host", machines), false);
  assert.equal(isMachineReady("Workstation-Remote", machines), false);
  assert.equal(isMachineReady(" workstation-remote ", machines), false);
  assert.equal(isMachineReady("workstation-remote", null), false);
  // Invalid non-null values fail closed even if a malformed machines entry exists.
  for (const bad of ["", " ", "a/b", 123, false, {}]) {
    assert.equal(isMachineReady(bad, machines), false, `expected fail-closed for ${JSON.stringify(bad)}`);
  }
});

test("focusedMachine and hereFolder enforce same-machine ready CWD", () => {
  const REMOTE = "workstation-remote";
  const readyMachines = [{ name: null, layout: "ready" }, { name: REMOTE, layout: "ready" }, { name: "other", layout: "ready" }];
  const envSpaces = [
    { id: "s1", name: "Local", machine: null, folder: "/home/dev/local" },
    { id: `${REMOTE}/s9`, name: "Remote", machine: REMOTE, folder: "/srv/app" },
    { id: "other/s2", name: "Other", machine: "other", folder: "/srv/other" },
  ];

  assert.equal(focusedMachine({ spaces: envSpaces, focused: { space: "s1" } }), null);
  assert.equal(focusedMachine({ spaces: envSpaces, focused: { space: `${REMOTE}/s9` } }), REMOTE);
  assert.equal(focusedMachine({ spaces: envSpaces, focused: null }), null);

  // Local source + local focus -> allowed; local source + remote focus -> blocked.
  assert.deepEqual(
    hereFolder({ sourceMachine: null, machines: readyMachines, spaces: envSpaces, focused: { space: "s1", cwd: "/home/dev/local/sub" } }),
    { cwd: "/home/dev/local/sub", reason: null },
  );
  assert.equal(
    hereFolder({ sourceMachine: null, machines: readyMachines, spaces: envSpaces, focused: { space: `${REMOTE}/s9`, cwd: "/srv/app" } }).cwd,
    null,
  );

  // Remote source + matching ready focus -> allowed (uses focused.cwd or space.folder).
  assert.deepEqual(
    hereFolder({ sourceMachine: REMOTE, machines: readyMachines, spaces: envSpaces, focused: { space: `${REMOTE}/s9`, cwd: "/srv/app/api/" } }),
    { cwd: "/srv/app/api", reason: null },
  );
  assert.deepEqual(
    hereFolder({ sourceMachine: REMOTE, machines: readyMachines, spaces: envSpaces, focused: { space: `${REMOTE}/s9` } }),
    { cwd: "/srv/app", reason: null },
  );

  // Remote source + local focus, different remote focus, missing focus, or not ready -> blocked.
  assert.equal(
    hereFolder({ sourceMachine: REMOTE, machines: readyMachines, spaces: envSpaces, focused: { space: "s1", cwd: "/home/dev/local" } }).cwd,
    null,
  );
  assert.equal(
    hereFolder({ sourceMachine: REMOTE, machines: readyMachines, spaces: envSpaces, focused: { space: "other/s2", cwd: "/srv/other" } }).cwd,
    null,
  );
  assert.equal(
    hereFolder({ sourceMachine: REMOTE, machines: readyMachines, spaces: envSpaces, focused: { cwd: "/srv/app" } }).cwd,
    null,
  );
  assert.equal(
    hereFolder({
      sourceMachine: REMOTE,
      machines: [{ name: REMOTE, layout: "unavailable" }],
      spaces: envSpaces,
      focused: { space: `${REMOTE}/s9`, cwd: "/srv/app" },
    }).cwd,
    null,
  );
  assert.equal(
    hereFolder({ sourceMachine: "", machines: readyMachines, spaces: envSpaces, focused: { space: "s1", cwd: "/home/dev/local" } }).cwd,
    null,
  );
});

// ---------------------------------------------------------------- cross-host live identity & collisions

test("remote live terminal namespaces raw id and avoids cross-host collisions", () => {
  const REMOTE = "workstation-remote";
  const machines = [{ name: null, layout: "ready" }, { name: REMOTE, layout: "ready" }, { name: "other", layout: "ready" }];
  const envSpaces = [
    { id: "s1", name: "Local", machine: null, tabs: [{ id: "tb1", name: "local-tab" }] },
    { id: `${REMOTE}/s9`, name: "Remote", machine: REMOTE, tabs: [{ id: `${REMOTE}/tb9`, name: "remote-tab" }] },
    { id: "other/s2", name: "Other", machine: "other", tabs: [{ id: "other/tb2", name: "other-tab" }] },
  ];
  const panes = [
    { pane: "p1", terminal: "t1", tab: "tb1" },
    { pane: `${REMOTE}/p9`, terminal: `${REMOTE}/t1`, tab: `${REMOTE}/tb9` },
    { pane: "other/p2", terminal: "other/t1", tab: "other/tb2" },
  ];
  const terminals = [
    { address: "t1", state: "live", status: "idle" },
    { address: `${REMOTE}/t1`, state: "live", status: "working" },
    { address: "other/t1", state: "live", status: "idle" },
  ];
  const remoteLiveRaw = { ...raw, machine: REMOTE, cwd: "/srv/app", workspace_root: "/srv/app", live_terminal: { terminal_id: "t1", status: "working" } };
  const remoteLive = normalizeItem(remoteLiveRaw);
  const env = { sourceMachine: REMOTE, machines, spaces: envSpaces, panes, terminals };

  const target = liveTarget(remoteLive, env);
  assert.equal(target.address, `${REMOTE}/t1`);
  assert.equal(target.pane.pane, `${REMOTE}/p9`);
  assert.equal(target.space.id, `${REMOTE}/s9`);

  const plan = planActions(remoteLive, resolve(remoteLiveRaw, null), env);
  assert.deepEqual(plan.actions.map((a) => a.cmd), [{ name: "pane.focus", args: { terminal: `${REMOTE}/t1` } }]);

  // Without a matching remote pane, uses agent.focus with namespaced terminal (never bare local pane).
  const noPanePlan = planActions(remoteLive, resolve(remoteLiveRaw, null), { ...env, panes: [panes[0], panes[2]] });
  assert.deepEqual(noPanePlan.actions.map((a) => a.cmd), [{ name: "agent.focus", args: { terminal: `${REMOTE}/t1` } }]);

  // If only bare local "t1" is live (no "workstation-remote/t1"), remote never focuses bare "t1".
  const bareOnlyEnv = { ...env, terminals: [{ address: "t1", state: "live" }], panes: [panes[0]] };
  assert.equal(liveTarget(remoteLive, bareOnlyEnv), null);

  // Foreign-prefixed terminal id is rejected for the selected remote.
  const foreignLive = normalizeItem({ ...raw, machine: REMOTE, live_terminal: { terminal_id: "other/t1" } });
  assert.equal(liveTarget(foreignLive, env), null);
});

test("live focus and resume require exact source machine and readiness", () => {
  const REMOTE = "workstation-remote";
  const readyMachines = [{ name: null, layout: "ready" }, { name: REMOTE, layout: "ready" }, { name: "other", layout: "ready" }];
  const remoteLiveRaw = { ...raw, machine: REMOTE, cwd: "/srv/app", live_terminal: { terminal_id: "t1" } };
  const remoteLive = normalizeItem(remoteLiveRaw);
  const remoteLaunch = { cwd: "/srv/app", argv: ["fast-agent", "go", "--resume", "sess-1"] };
  const baseEnv = {
    spaces: [{ id: `${REMOTE}/s9`, name: "Remote", machine: REMOTE, folder: "/srv/app", tabs: [{ id: `${REMOTE}/tb9`, name: "1" }] }],
    panes: [{ pane: `${REMOTE}/p9`, terminal: `${REMOTE}/t1`, tab: `${REMOTE}/tb9`, cwd: "/srv/app" }],
    terminals: [{ address: `${REMOTE}/t1`, state: "live" }],
  };

  // Remote not ready / unknown -> blocks even live focus.
  for (const machines of [[{ name: REMOTE, layout: "unavailable" }], [{ name: REMOTE, layout: "connecting" }], []]) {
    const env = { ...baseEnv, sourceMachine: REMOTE, machines };
    assert.equal(liveTarget(remoteLive, env), null);
    const plan = planActions(remoteLive, resolve(remoteLiveRaw, remoteLaunch), env);
    assert.equal(plan.actions.length, 0);
    assert.equal(plan.banner?.tone, "remote");
  }

  // Local source never acts on a remote item even when remote is ready and live.
  assert.equal(liveTarget(remoteLive, { ...baseEnv, sourceMachine: null, machines: readyMachines }), null);
  assert.equal(planActions(remoteLive, resolve(remoteLiveRaw, remoteLaunch), { ...baseEnv, sourceMachine: null, machines: readyMachines }).actions.length, 0);

  // Remote source never acts on an unstamped local item or a different remote's item.
  const localRaw = { ...raw, machine: "local", live_terminal: { terminal_id: "t1" } };
  const otherRaw = { ...raw, machine: "other", live_terminal: { terminal_id: "t1" } };
  for (const wrongRaw of [localRaw, otherRaw]) {
    const wrong = normalizeItem(wrongRaw);
    const env = { ...baseEnv, sourceMachine: REMOTE, machines: readyMachines };
    assert.equal(liveTarget(wrong, env), null);
    assert.equal(planActions(wrong, resolve(wrongRaw, remoteLaunch), env).actions.length, 0);
  }

  // Invalid non-null sourceMachine fails closed.
  assert.equal(planActions(normalizeItem(raw), resolve(), { ...baseEnv, sourceMachine: "", machines: readyMachines }).actions.length, 0);
});

// ---------------------------------------------------------------- remote routing

test("remote resume targets namespaced remote space and passes explicit alias for space.new", () => {
  const REMOTE = "workstation-remote";
  const machines = [{ name: null, layout: "ready" }, { name: REMOTE, layout: "ready" }, { name: "other", layout: "ready" }];
  const remoteCwd = "/srv/finder/sub";
  const remoteLaunch = { cwd: remoteCwd, argv };
  const remoteItem = normalizeItem({
    ...raw,
    uid: `${REMOTE}:sess-1`,
    machine: REMOTE,
    cwd: remoteCwd,
    workspace: "finder",
    workspace_root: "/srv/finder",
  });
  const envSpaces = [
    { id: "local-same", name: "Local decoy", machine: null, active: true, folder: remoteCwd, tabs: [] },
    { id: "other/s2", name: "Other decoy", machine: "other", active: true, folder: remoteCwd, tabs: [] },
    { id: `${REMOTE}/s9`, name: "Remote Finder", machine: REMOTE, active: false, folder: "/srv/finder/other", tabs: [{ id: `${REMOTE}/tb9`, name: "1" }] },
  ];
  const env = {
    sourceMachine: REMOTE,
    machines,
    home: "/home/dev",
    spaces: envSpaces,
    panes: [{ pane: `${REMOTE}/p9`, terminal: `${REMOTE}/t9`, tab: `${REMOTE}/tb9`, cwd: remoteCwd }],
    focused: { space: `${REMOTE}/s9`, tab: `${REMOTE}/tb9`, pane: `${REMOTE}/p9`, cwd: remoteCwd },
  };

  const plan = planActions(remoteItem, resolve(remoteItem, remoteLaunch), env);
  assert.deepEqual(plan.actions.map((a) => a.id), ["tab", "background", "space"]);
  assert.deepEqual(plan.actions[0].cmd, {
    name: "tab.new",
    args: { name: "Resume the Finder notes", space: `${REMOTE}/s9`, folder: remoteCwd, argv, focus: true },
  });
  assert.deepEqual(plan.actions[1].cmd, {
    name: "tab.new",
    args: { name: "Resume the Finder notes", space: `${REMOTE}/s9`, folder: remoteCwd, argv, focus: false },
  });
  assert.equal(plan.actions[2].cmd.name, "space.new");
  assert.equal(plan.actions[2].cmd.args.machine, REMOTE);
  assert.equal(plan.actions[2].cmd.args.folder, remoteCwd);

  // Without a matching remote space, never silently falls back to local or another remote's space.
  const noMatchPlan = planActions(remoteItem, resolve(remoteItem, remoteLaunch), { ...env, spaces: envSpaces.slice(0, 2), panes: [] });
  assert.deepEqual(noMatchPlan.actions.map((a) => a.id), ["space"]);
  assert.equal(noMatchPlan.actions[0].cmd.name, "space.new");
  assert.equal(noMatchPlan.actions[0].cmd.args.machine, REMOTE);

  // A remote space with an unprefixed id is still targeted as namespaced; a mismatched prefix is ignored.
  const bareIdSpaces = [
    { id: "other/s9", name: "Bad prefix", machine: REMOTE, folder: remoteCwd, tabs: [] },
    { id: "s9", name: "Bare remote id", machine: REMOTE, folder: remoteCwd, tabs: [] },
  ];
  const barePlan = planActions(remoteItem, resolve(remoteItem, remoteLaunch), { ...env, spaces: bareIdSpaces, panes: [] });
  assert.equal(barePlan.actions[0].cmd.name, "tab.new");
  assert.equal(barePlan.actions[0].cmd.args.space, `${REMOTE}/s9`);
});

test("Here fails closed when the window points at another machine's terminal or lost space", () => {
  const env = { spaces: [{ id: "s1", machine: null, folder: "/local" }] };
  assert.equal(hereFolder({ ...env, focused: { space: "s1", terminal: "remote/t1", cwd: "/remote" } }).cwd, null);
  const displaced = { ...env, focused: { space: "remote/s1", cwd: "/remote" } };
  assert.equal(focusedMachine(displaced), "remote");
  assert.equal(hereFolder(displaced).cwd, null);
});

// ---------------------------------------------------------------- size & effort

test("size counters are labeled, compact, and never a false zero", () => {
  const heavy = normalizeItem({ ...raw, user_turns: 34, total_tokens: 2_480_000, indexed_tool_calls: 212, indexed_tool_calls_lower_bound: false });
  assert.deepEqual(sizeSummary(heavy), { text: "34 turns · 212 calls", effort: "heavy" });
  assert.deepEqual(sizeDetails(heavy), [["User turns", "34"], ["Tool calls", "212"], ["Tokens used", "2,480,000"]]);

  const bounded = normalizeItem({ ...raw, user_turns: 6, total_tokens: 410_000, indexed_tool_calls: 48, indexed_tool_calls_lower_bound: true });
  assert.equal(sizeSummary(bounded).text, "6 turns · ≥48 calls");
  assert.equal(sizeDetails(bounded)[1][1], "≥ 48 (lower bound)");

  // Unknown tool calls fall back to usage tokens in the row and read "Unknown" in details.
  const small = normalizeItem({ ...raw, user_turns: 1, total_tokens: 52_000, indexed_tool_calls: null });
  assert.deepEqual(sizeSummary(small), { text: "1 turn · 52k tok", effort: "small" });
  assert.equal(sizeDetails(small)[1][1], "Unknown");

  // Older bridges (or junk values) report nothing rather than zeros.
  const missing = normalizeItem({ ...raw, user_turns: "7", total_tokens: -1 });
  assert.equal(sizeSummary(missing), null);
  assert.deepEqual(sizeDetails(missing).map(([, v]) => v), ["Unknown", "Unknown", "Unknown"]);
  // A genuine zero stays zero.
  assert.equal(sizeSummary(normalizeItem({ ...raw, user_turns: 0, indexed_tool_calls: 0 })).text, "0 turns · 0 calls");
});

test("zero indexed token usage means no usage was recorded", () => {
  const item = normalizeItem({ ...raw, user_turns: 3, total_tokens: 0 });
  assert.equal(sizeSummary(item).text, "3 turns");
  assert.equal(sizeDetails(item)[2][1], "Unknown");
});
