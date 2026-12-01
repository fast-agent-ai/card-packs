// Session Finder: find any fast-agent session and get back to it.
//
// A keyboard-first palette over the session-finder index (the same Python index the
// `/sessions` browser uses, reached through its JSON bridge). Type to search, ↑/↓ to move,
// Enter to go: a live session is focused where it runs; a stopped one is resumed in a new
// tab of the local space already in its folder, else in a new space on this computer.
//
// Open it from the command palette ("Session Finder") or bind a key in keys.json:
//   "global": { "ctrl-shift-j": { "command": "mod.open", "args": { "name": "session-finder" } } }
//
// Props (all optional, for mods opening it with openOverlay): { scope, query, bridge }.
// The bridge path can also be set in settings.js for this installation.

import { View, div, svg } from "gpui-kit";
import { v_flex, h_flex, InputState, Input, ScrollHandle, Popup } from "gpui-base";
import { bridgePath } from "./settings.js";
import {
  exec, run, theme, settings, props, closeOverlay, home, checking,
  spaces, panes, terminals, focused, machines, notify as toast,
} from "herdr";
import {
  SCOPES, defaultBridgePath, searchArgs, resolveArgs, parseBridge, normalizeItems,
  groupRows, planActions, hereFolder, isTombstone, isLocalMachine, displayTitle,
  relTime, absTime, tildify, baseName, isMachineReady, focusedMachine, sizeSummary, sizeDetails,
} from "./logic.js";
import { bridgeRequest, bindBridgeResult } from "./machine_bridge.js";

const ICON = (name) => `mods/workspace-chrome/${name}.svg`;
const FINDER_VERSION = "0.4.0"; // first release containing the bridge protocol used here
const MACHINE_POLL_MS = 800;
const SEARCH_TIMEOUT = 20000;
const RESOLVE_TIMEOUT = 20000;
const CACHE_MS = 15000;
const WIDE = 760; // card width (logical px) above which the preview sits beside the list

// A color with an alpha, for tinted badges; theme colors are #rgb / #rrggbb(aa).
function tint(c, a) {
  if (typeof c !== "string") return c;
  let h = c.trim();
  if (/^#[0-9a-f]{3}$/i.test(h)) h = `#${h[1]}${h[1]}${h[2]}${h[2]}${h[3]}${h[3]}`;
  if (/^#[0-9a-f]{8}$/i.test(h)) h = h.slice(0, 7);
  if (!/^#[0-9a-f]{6}$/i.test(h)) return c;
  return h + Math.round(Math.max(0, Math.min(1, a)) * 255).toString(16).padStart(2, "0");
}

export default class SessionFinder extends View {
  init(_props, cx) {
    const p = props() ?? {};
    this.bridge = p.bridge || bridgePath || defaultBridgePath(home());
    const savedScope = localStorage.getItem("scope");
    this.scope = SCOPES.some((s) => s.id === p.scope) ? p.scope : SCOPES.some((s) => s.id === savedScope) ? savedScope : "all";
    this.query = typeof p.query === "string" ? p.query : "";
    this.items = [];
    this.status = "pending"; // pending | ready | error
    this.error = null;
    this.loading = false;
    this.selUid = null;
    this.searchSeq = 0;
    this.previewSeq = 0;
    this.actionSeq = 0;
    this.cache = new Map(); // uid -> { state: "loading" | "ok" | "error", data?, error?, at }
    this.acting = null; // { uid, id } while an invoked action re-resolves
    this.actionError = null;
    this.closed = false;
    this.width = null;
    this.inputFocused = true;
    // Which Herdr machine's index is browsed: null is this computer. Defaults to the
    // focused space's machine; a remote one is only queried while Herdr reports it ready.
    this.machine = null;
    this.machine = focusedMachine(this.env()) ?? null;
    this.hostGen = 0; // bumped on every host switch/disconnect: older async answers are dropped
    this.machineMenu = false;
    this.machineKey = this.machinesKey();
    this.wasReady = this.machineReady();

    this.handle = cx.focus_handle();
    this.scroll = ScrollHandle.new();
    this.input = InputState.new({
      placeholder: "Search titles, prompts, folders…   @dir  model:x  since:7d  is:pinned",
      value: this.query,
    });
    this.input.on("change", (_e, cx) => {
      const q = this.input.value();
      if (q === this.query) return;
      this.query = q;
      this.search(cx, false);
    });
    this.input.on("submit", (e, cx) => this.invoke(e?.secondary ? "alternate" : 0, cx));
    this.input.on("focus", (_e, cx) => { this.inputFocused = true; cx.notify(); });
    this.input.on("blur", (_e, cx) => { this.inputFocused = false; cx.notify(); });
    this.input.focus();

    // `herdr-app check` runs init for real: describe the first frame, start nothing.
    if (checking()) return;
    cx.timer.after(400, () => { if (!this.closed) this.input.focus(); });
    cx.timer.every(MACHINE_POLL_MS, (cx) => this.watchMachines(cx));
    this.search(cx, true);
  }

  close() {
    this.closed = true;
  }

  dismiss() {
    this.closed = true;
    const id = props()?.overlay;
    if (id) closeOverlay(id);
  }

  // ------------------------------------------------------------ data

  env() {
    return {
      spaces: spaces(), panes: panes(), terminals: terminals(), focused: focused(), home: home(),
      sourceMachine: this.machine, machines: machines(),
    };
  }

  // ------------------------------------------------------------ machines

  machineReady(machine = this.machine) {
    return isMachineReady(machine, machines());
  }

  /** "ready" | "loading" | "unavailable" for a machine (this computer is always ready). */
  machineState(machine = this.machine) {
    if (machine == null || this.machineReady(machine)) return "ready";
    const m = machines().find((x) => x.name === machine);
    return m?.layout === "loading" ? "loading" : "unavailable";
  }

  machineName(machine = this.machine) {
    return machine == null ? "This computer" : machine;
  }

  /** This computer first, then every named machine Herdr knows (and the selected one, always). */
  machineList() {
    const names = [];
    for (const m of machines()) if (m.name != null && !names.includes(m.name)) names.push(m.name);
    if (this.machine != null && !names.includes(this.machine)) names.push(this.machine);
    return [null, ...names].map((name) => ({ name, state: this.machineState(name) }));
  }

  machinesKey() {
    try { return JSON.stringify(machines()); } catch { return ""; }
  }

  /** Drops every pending search, preview and action answer, and anything shown for the old host. */
  resetHost() {
    this.hostGen += 1;
    this.searchSeq += 1;
    this.previewSeq += 1;
    this.actionSeq += 1;
    this.acting = null;
    this.actionError = null;
    this.items = [];
    this.selUid = null;
    this.cache.clear();
    this.error = null;
    this.loading = false;
  }

  setMachine(machine, cx) {
    this.machineMenu = false;
    if (machine === this.machine || !this.machineReady(machine)) { cx.notify(); return; }
    this.machine = machine;
    this.resetHost();
    this.status = "pending";
    this.wasReady = true;
    this.search(cx, true);
    this.input.focus();
    cx.notify();
  }

  cycleMachine(delta, cx) {
    const list = this.machineList();
    const at = Math.max(0, list.findIndex((m) => m.name === this.machine));
    const n = list.length;
    for (let step = 1; step < n; step++) {
      const m = list[(((at + delta * step) % n) + n) % n];
      if (m.state === "ready") return this.setMachine(m.name, cx);
    }
  }

  /** Follows Herdr's machine states: a disconnect clears the host's state (no fallback);
   *  a reconnect of the selected host searches again. */
  watchMachines(cx) {
    if (this.closed) return;
    const key = this.machinesKey();
    const ready = this.machineReady();
    if (ready !== this.wasReady) {
      this.wasReady = ready;
      if (!ready) {
        this.resetHost();
        this.status = "offline";
      } else if (this.status === "offline") {
        this.search(cx, true);
      }
      cx.notify();
    } else if (key !== this.machineKey) {
      cx.notify();
    }
    this.machineKey = key;
  }

  /** Runs the bridge on `machine` (null: this computer) through Herdr; never another host's. */
  async callBridge(args, timeout, machine) {
    const req = bridgeRequest(this.bridge, args, machine, machines());
    if (!req.ok) return req;
    let parsed;
    try {
      const r = await exec("python3", req.argv, { timeout, on: machine });
      parsed = parseBridge(r);
    } catch (e) {
      parsed = parseBridge(null, e);
    }
    return bindBridgeResult(parsed, machine);
  }

  /** True while an answer started for (gen, host) still belongs on screen. */
  current(gen, host) {
    return !this.closed && gen === this.hostGen && host === this.machine;
  }

  here() {
    return hereFolder(this.env());
  }

  /** Runs a search; only the newest one may land (results of older ones are dropped). */
  search(cx, immediate) {
    if (checking()) return;
    const seq = ++this.searchSeq;
    const gen = this.hostGen;
    const host = this.machine;
    if (!this.machineReady(host)) {
      // Loading or gone: nothing to search, and no other machine stands in for it.
      this.resetHost();
      this.status = "offline";
      this.wasReady = false;
      cx.notify();
      return;
    }
    this.loading = true;
    cx.notify();
    cx.spawn(async (cx) => {
      if (!immediate) await cx.sleep(140);
      if (seq !== this.searchSeq || !this.current(gen, host)) return;
      const here = this.scope === "here" ? this.here() : null;
      if (this.scope === "here" && !here.cwd) {
        this.items = [];
        this.status = "ready";
        this.error = null;
        this.loading = false;
        cx.notify();
        return;
      }
      const r = await this.callBridge(searchArgs(this.bridge, this.query, this.scope, here?.cwd ?? null).slice(1), SEARCH_TIMEOUT, host);
      if (seq !== this.searchSeq || !this.current(gen, host)) return;
      this.loading = false;
      if (r.ok) {
        this.items = normalizeItems(r.data);
        this.status = "ready";
        this.error = null;
        if (!this.items.some((it) => it.uid === this.selUid)) this.selUid = this.items[0]?.uid ?? null;
        this.revealSelection();
        this.schedulePreview(cx);
      } else {
        this.status = "error";
        this.error = r.error;
      }
      cx.notify();
    });
  }

  selected() {
    return this.items.find((it) => it.uid === this.selUid) ?? null;
  }

  /** Resolves the selected session shortly after the selection settles, for the preview. */
  schedulePreview(cx) {
    if (checking()) return;
    const it = this.selected();
    if (!it || isTombstone(it)) return;
    const c = this.cache.get(it.uid);
    if (c && (c.state === "loading" || Date.now() - c.at < CACHE_MS)) return;
    const seq = ++this.previewSeq;
    const gen = this.hostGen;
    const host = this.machine;
    cx.spawn(async (cx) => {
      await cx.sleep(180);
      if (seq !== this.previewSeq || !this.current(gen, host) || this.selUid !== it.uid) return;
      if (!this.machineReady(host)) return;
      this.cache.set(it.uid, { state: "loading", at: Date.now() });
      cx.notify();
      const r = await this.callBridge(resolveArgs(this.bridge, it.uid).slice(1), RESOLVE_TIMEOUT, host);
      // Keyed by uid within this host's cache (cleared on a switch), so a late answer
      // is still right for its own session, and never lands on another host.
      if (!this.current(gen, host)) return;
      this.cache.set(it.uid, r.ok ? { state: "ok", data: r.data, at: Date.now() } : { state: "error", error: r.error, at: Date.now() });
      cx.notify();
    });
  }

  resolvedFor(it) {
    const c = it ? this.cache.get(it.uid) : null;
    if (!c || c.state === "loading") return undefined;
    if (c.state === "error") return { error: c.error };
    return c.data;
  }

  plan(it) {
    return planActions(it, this.resolvedFor(it), this.env());
  }

  /**
   * Runs an action on the selected session: always re-resolves first, then plans again
   * against Herdr's current spaces, so a session that went live is focused, not resumed twice.
   * `which`: an index into the plan's actions, an action id, or "alternate".
   */
  invoke(which, cx, uid) {
    const it = uid ? this.items.find((x) => x.uid === uid) : this.selected();
    if (!it || this.acting || this.loading || this.status !== "ready" || checking()) return;
    if (!this.machineReady()) {
      this.actionError = { message: `${this.machineName()} isn't connected in Herdr. Reconnect it and try again.` };
      cx.notify();
      return;
    }
    const before = this.plan(it);
    let id;
    if (typeof which === "number") id = before.actions[which]?.id;
    else if (which === "alternate") id = before.actions.find((a) => a.id === "background")?.id;
    else id = which;
    if (!id && before.pending) {
      if (which === "alternate") id = "background";
      else if (which === 0) id = "primary";
    }
    if (!id) {
      if (before.banner) this.actionError = { message: before.banner.detail };
      cx.notify();
      return;
    }
    const seq = ++this.actionSeq;
    const gen = this.hostGen;
    const host = this.machine;
    this.acting = { uid: it.uid, id };
    this.actionError = null;
    cx.notify();
    cx.spawn(async (cx) => {
      const r = await this.callBridge(resolveArgs(this.bridge, it.uid).slice(1), RESOLVE_TIMEOUT, host);
      if (seq !== this.actionSeq || !this.current(gen, host)) return;
      this.acting = null;
      if (!r.ok) {
        this.cache.set(it.uid, { state: "error", error: r.error, at: Date.now() });
        this.actionError = r.error;
        cx.notify();
        return;
      }
      this.cache.set(it.uid, { state: "ok", data: r.data, at: Date.now() });
      const fresh = planActions(it, r.data, this.env());
      let act = id === "primary" ? fresh.actions[0] : fresh.actions.find((a) => a.id === id);
      // Never start a second copy of a session that is running now.
      if (fresh.actions[0]?.id === "focus") act = fresh.actions[0];
      if (!act) {
        this.actionError = { message: fresh.banner?.detail ?? "That option isn't available any more." };
        cx.notify();
        return;
      }
      // The host may have dropped while resolving: never dispatch against a stale plan.
      if (!this.machineReady(host)) {
        this.actionError = { message: `${this.machineName(host)} disconnected before it could open. Reconnect it in Herdr and try again.` };
        cx.notify();
        return;
      }
      this.dismiss();
      run(act.cmd.name, act.cmd.args);
      if (act.toast) toast({ ...act.toast, level: "info", timeout: 4000 });
    });
  }

  // ------------------------------------------------------------ navigation

  move(delta, cx) {
    if (!this.items.length) return;
    const i = Math.max(0, this.items.findIndex((it) => it.uid === this.selUid));
    const order = this.orderedIndexes();
    const at = Math.max(0, order.indexOf(i));
    const next = Math.max(0, Math.min(order.length - 1, at + delta));
    this.select(this.items[order[next]].uid, cx);
  }

  /** Item indexes in the order the list shows them (pinned may be lifted to the top). */
  orderedIndexes() {
    return groupRows(this.items, this.query).filter((r) => r.type === "item").map((r) => r.index);
  }

  select(uid, cx) {
    if (uid === this.selUid) return;
    this.selUid = uid;
    this.actionError = null;
    this.revealSelection();
    this.schedulePreview(cx);
    cx.notify();
  }

  revealSelection() {
    const rows = groupRows(this.items, this.query);
    let i = rows.findIndex((r) => r.type === "item" && this.items[r.index]?.uid === this.selUid);
    if (i < 0) return;
    // Show the section title too when the selection is its first row.
    if (i > 0 && rows[i - 1].type === "head") i -= 1;
    this.scroll.scroll_to_item(i);
  }

  setScope(id, cx) {
    if (id === this.scope) return;
    this.scope = id;
    localStorage.setItem("scope", id);
    this.items = [];
    this.status = "pending";
    this.error = null;
    this.selUid = null;
    this.search(cx, true);
    this.input.focus();
    cx.notify();
  }

  cycleScope(delta, cx) {
    const i = SCOPES.findIndex((s) => s.id === this.scope);
    this.setScope(SCOPES[(i + delta + SCOPES.length) % SCOPES.length].id, cx);
  }

  onKey(e, cx) {
    const k = e.key;
    const m = e.modifiers ?? {};
    const mod = m.control || m.platform;
    if (k === "escape" && this.machineMenu) {
      this.machineMenu = false;
      cx.notify();
    } else if (k === "escape") {
      this.dismiss();
    } else if (k === "down" || (m.control && (k === "n" || k === "j"))) {
      this.move(1, cx);
    } else if (k === "up" || (m.control && (k === "p" || k === "k"))) {
      this.move(-1, cx);
    } else if (k === "pagedown") {
      this.move(8, cx);
    } else if (k === "pageup") {
      this.move(-8, cx);
    } else if (k === "tab" || (m.alt && k === "t")) {
      this.cycleScope(m.shift ? -1 : 1, cx);
    } else if (m.alt && k === "m") {
      this.cycleMachine(m.shift ? -1 : 1, cx);
    } else if (mod && k === "r") {
      this.cache.clear();
      this.search(cx, true);
    } else if (m.alt && (k === "n" || k === "s")) {
      this.invoke(k === "n" ? "space" : "split", cx);
    } else if (k === "enter" && !this.inputFocused) {
      this.invoke(mod ? "alternate" : 0, cx);
    } else {
      return;
    }
    cx.stop_propagation();
  }

  // ------------------------------------------------------------ pieces

  kbd(t, text) {
    return div().px(5).h(18).flex().items_center().rounded(4).border_1().border_color(t.border).bg(t.raised)
      .text_size(10.5).text_color(t.muted).child(text);
  }

  badge(t, label, color, opts = {}) {
    return h_flex().h(20).px(7).gap(5).items_center().rounded(10).flex_none()
      .bg(opts.solid ? color : tint(color, 0.14)).border_1().border_color(tint(color, opts.solid ? 1 : 0.35))
      .text_size(10.5).font_semibold().text_color(opts.solid ? t.background : color)
      .when(Boolean(opts.dot), (el) => el.child(div().size(6).rounded(3).bg(color).when(Boolean(opts.pulse), (d) => d.loop("opacity", { from: 0.35, to: 1, period: 1400 }))))
      .when(Boolean(opts.icon), (el) => el.child(svg(ICON(opts.icon)).size(11).text_color(opts.solid ? t.background : color)))
      .child(label);
  }

  statusBadges(t, it, plan) {
    const out = [];
    if (isTombstone(it)) out.push(this.badge(t, "Pruned", t.dim, { icon: "archive" }));
    else if (plan.live) out.push(this.badge(t, plan.live.status === "blocked" ? "Live · needs you" : "Live", plan.live.status === "blocked" ? t.blocked : t.working, { dot: true, pulse: true }));
    else if (!it.resumable) out.push(this.badge(t, "Not resumable", t.blocked));
    else out.push(this.badge(t, "Stopped", t.muted));
    if (it.pinned) out.push(this.badge(t, "Pinned", t.accent, { icon: "pin" }));
    if (it.kind && it.kind !== "human") out.push(this.badge(t, it.kind[0].toUpperCase() + it.kind.slice(1), t.ansi5 ?? t.muted));
    if (!isLocalMachine(it.machine)) out.push(this.badge(t, it.machine, t.ansi4 ?? t.muted, { icon: "server" }));
    return out;
  }

  /** The leading mark of a list row: what state the session is in, at a glance. */
  rowMark(t, it) {
    const box = (el) => h_flex().w(16).h(16).flex_none().items_center().justify_center().child(el);
    if (isTombstone(it)) return box(div().text_size(12).text_color(t.dim).child("⊘"));
    if (it.live) return box(div().size(8).rounded(4).bg(t.working).loop("opacity", { from: 0.35, to: 1, period: 1400 }));
    if (it.pinned) return box(svg(ICON("pin")).size(12).text_color(t.accent));
    if (!it.resumable) return box(div().size(7).rounded(4).border_1().border_color(t.dim));
    return box(div().size(6).rounded(3).bg(tint(t.muted, 0.55)));
  }

  /** Labeled size in a row: quiet for small sessions, brighter for long or tool-heavy ones. */
  sizeLabel(t, size, dead) {
    const heavy = size.effort === "heavy" && !dead;
    return div().flex_none().text_size(10.5).when(heavy, (el) => el.font_medium())
      .text_color(heavy ? t.foreground : size.effort === "small" || dead ? t.dim : t.muted)
      .child(size.text);
  }

  row(t, it, sel) {
    const dead = isTombstone(it);
    const sub = [baseName(it.workspace || it.cwd) || tildify(it.cwd, home()), it.model].filter(Boolean).join("  ·  ");
    const size = sizeSummary(it);
    return h_flex()
      .id(`sa-row-${it.uid}`)
      .h(50)
      .mx(6)
      .pl(8)
      .pr(10)
      .gap(10)
      .items_center()
      .rounded(8)
      .cursor_pointer()
      .relative()
      .when(sel, (el) => el.bg(t.selected ?? t.hover))
      .when(!sel, (el) => el.hover((s) => s.bg(t.hover)))
      .on_click((e, cx) => {
        if (e.click_count >= 2) this.invoke(0, cx, it.uid);
        else this.select(it.uid, cx);
        this.input.focus();
      })
      .when(sel, (el) => el.child(div().absolute().left(0).top(12).bottom(12).w(3).rounded(2).bg(t.accent)))
      .child(this.rowMark(t, it))
      .child(
        v_flex().flex_1().min_w(0).gap(3)
          .child(div().truncate().text_size(13).text_color(dead ? t.dim : t.foreground).when(sel, (d) => d.font_medium()).when(dead, (d) => d.line_through()).child(displayTitle(it)))
          .child(h_flex().gap(8).min_w(0).text_size(11.5)
            .child(div().flex_1().min_w(0).truncate().text_color(t.dim).child(sub || "—"))
            .when(Boolean(size), (el) => el.child(this.sizeLabel(t, size, dead)))),
      )
      .child(
        v_flex().flex_none().items_end().gap(4)
          .child(div().text_size(11).text_color(sel ? t.muted : t.dim).child(relTime(it.last_activity_ms)))
          .when(Boolean(it.live), (el) => el.child(div().text_size(9.5).font_semibold().text_color(t.working).child("LIVE")))
          .when(!it.live && it.kind !== "human" && !dead, (el) => el.child(div().text_size(9.5).text_color(t.dim).child(it.kind))),
      );
  }

  head(t, r, first) {
    return h_flex().h(28).px(16).pt(first ? 4 : 10).items_center().gap(6)
      .child(div().text_size(10.5).font_semibold().text_color(t.dim).child(r.label.toUpperCase()))
      .child(div().text_size(10.5).text_color(tint(t.dim, 0.7)).child(String(r.count)))
      .child(div().flex_1().h(1).ml(4).bg(t.border));
  }

  skeleton(t, n) {
    const bar = (w, h) => div().h(h).w(w).rounded(4).bg(t.raised);
    return v_flex().gap(2).pt(8).children(Array.from({ length: n }, (_, i) =>
      h_flex().h(50).mx(6).px(10).gap(10).items_center()
        .loop("opacity", { from: 0.45, to: 1, period: 1600 })
        .child(div().size(8).rounded(4).bg(t.raised))
        .child(v_flex().flex_1().gap(7).child(bar(`${82 - ((i * 17) % 40)}%`, 10)).child(bar(`${46 - ((i * 11) % 20)}%`, 8)))
        .child(bar(22, 8))));
  }

  /** A centered message in the list area: empty, error and missing-bridge states. */
  message(t, { icon, title, detail, tone, actions }) {
    const color = tone === "error" ? t.blocked : tone === "warn" ? t.done : t.muted;
    return v_flex().flex_1().min_h(0).items_center().justify_center().gap(10).px(28).py(24)
      .child(h_flex().size(40).rounded(12).items_center().justify_center().bg(tint(color, 0.12)).child(svg(ICON(icon)).size(19).text_color(color)))
      .child(div().text_size(14).font_semibold().text_color(t.foreground).text_center().child(title))
      .when(Boolean(detail), (el) => el.child(div().max_w(420).text_size(12).line_height(1.5).text_color(t.muted).text_center().whitespace_normal().child(detail)))
      .when(Boolean(actions?.length), (el) => el.child(h_flex().pt(4).gap(8).children(actions)));
  }

  smallButton(t, id, label, onClick) {
    return h_flex().id(id).h(28).px(12).items_center().rounded(7).border_1().border_color(t.input).bg(t.raised)
      .text_size(12).text_color(t.foreground).cursor_pointer().hover((s) => s.bg(t.hover))
      .on_click((_e, cx) => onClick(cx)).child(label);
  }

  /** The selected machine isn't ready in Herdr: say so, and offer only explicit choices. */
  offlineBody(t) {
    const name = this.machineName();
    const loading = this.machineState() === "loading";
    const actions = [this.smallButton(t, "sa-local", "Browse this computer", (cx) => this.setMachine(null, cx))];
    return this.message(t, loading
      ? { icon: "server", title: `Connecting to ${name}…`, detail: `Herdr is still loading ${name}. Its sessions appear here as soon as it's ready.`, actions }
      : { icon: "server", tone: "warn", title: `${name} is unavailable`, detail: `Herdr can't reach ${name} right now, so its sessions can't be listed or opened. Reconnect it in Herdr; this view picks it up again by itself.`, actions });
  }

  listBody(t) {
    if (this.status === "offline" || !this.machineReady()) return this.offlineBody(t);
    if (this.status === "pending") return this.skeleton(t, 7);
    if (this.status === "error") {
      const e = this.error ?? {};
      const remote = this.machine != null;
      const on = remote ? ` on ${this.machine}` : "";
      if (e.code === "bridge_missing" || e.code === "python_unavailable") {
        return this.message(t, {
          icon: "square-pen", tone: "warn",
          title: e.code === "python_unavailable" ? `python3 isn't available${on}` : remote ? `Session Finder isn't set up on ${this.machine}` : "Session Finder bridge not installed",
          detail: !remote
            ? `Expected ${tildify(this.bridge, home())}. Install or update the session-finder fast-agent plugin, then press Ctrl R.`
            : e.code === "python_unavailable"
              ? `Install python3 on ${this.machine} for session-finder ${FINDER_VERSION}, then press Ctrl R.`
              : `Install the session-finder ${FINDER_VERSION} (or newer) fast-agent plugin on ${this.machine} — it's looked for in $FAST_AGENT_HOME or ~/.fast-agent/plugins/session-finder — then press Ctrl R. Nothing is installed automatically.`,
          actions: [this.smallButton(t, "sa-retry", "Try again", (cx) => this.search(cx, true))],
        });
      }
      if (e.code === "index_unavailable") {
        return this.message(t, {
          icon: "layers", tone: "warn", title: `No Finder index yet${on}`,
          detail: `Run /sessions sweep in fast-agent${on} to discover existing sessions, then try again.`,
          actions: [this.smallButton(t, "sa-retry", "Try again", (cx) => this.search(cx, true))],
        });
      }
      return this.message(t, {
        icon: "x", tone: "error", title: `Couldn't search the index${on}`, detail: `${e.message ?? "Unknown error"}${e.code ? `  (${e.code})` : ""}`,
        actions: [this.smallButton(t, "sa-retry", "Try again", (cx) => this.search(cx, true))],
      });
    }
    if (!this.items.length) {
      const q = this.query.trim();
      const here = this.scope === "here" ? this.here() : null;
      const wider = this.scope !== "all" ? [this.smallButton(t, "sa-all", "Search all sessions", (cx) => this.setScope("all", cx))] : [];
      if (here && !here.cwd) return this.message(t, { icon: "folder", title: "No local folder in focus", detail: `${here.reason}. “Here” searches sessions recorded in the focused terminal's folder on this computer.`, actions: wider });
      if (q) return this.message(t, { icon: "search", title: `Nothing matches “${q}”`, detail: "Try fewer words, a folder (@repo), a model (model:sonnet) or a time (since:30d).", actions: wider });
      if (this.scope === "live") return this.message(t, { icon: "terminal", title: "No live sessions", detail: "Nothing from the index is running in a terminal right now.", actions: wider });
      if (here) return this.message(t, { icon: "folder", title: "No sessions here yet", detail: `Nothing recorded in ${tildify(here.cwd, home())}.`, actions: wider });
      return this.message(t, { icon: "layers", title: this.machine == null ? "The index is empty" : `The index on ${this.machine} is empty`, detail: `Run /sessions sweep in fast-agent${this.machine == null ? "" : ` on ${this.machine}`} to index existing sessions.` });
    }
    const rows = groupRows(this.items, this.query);
    return v_flex().id("sa-list").flex_1().min_h(0).py(6).overflow_y_scrollbar().track_scroll(this.scroll)
      .children(rows.map((r, i) => (r.type === "head" ? this.head(t, r, i === 0) : this.row(t, this.items[r.index], this.items[r.index].uid === this.selUid))));
  }

  // ------------------------------------------------------------ preview

  metaRow(t, label, value, opts = {}) {
    if (!value) return null;
    return h_flex().gap(12).items_start().min_w(0)
      .child(div().w(78).flex_none().text_size(11.5).text_color(t.dim).child(label))
      .child(div().flex_1().min_w(0).text_size(12).text_color(opts.color ?? t.foreground)
        .when(Boolean(opts.mono), (d) => d.font_family(settings().font_family ?? "monospace").text_size(11.5))
        .when(Boolean(opts.path), (d) => d.whitespace_nowrap().overflow_hidden().text_ellipsis_start())
        .when(!opts.path, (d) => d.truncate())
        .child(value));
  }

  banner(t, b) {
    const color = { tomb: t.dim, remote: t.ansi4 ?? t.accent, warn: t.done, error: t.blocked }[b.tone] ?? t.muted;
    const icon = { tomb: "archive", remote: "server", warn: "circle-check", error: "x" }[b.tone] ?? "x";
    return h_flex().gap(10).items_start().p(12).rounded(9).bg(tint(color, 0.1)).border_1().border_color(tint(color, 0.35))
      .child(svg(ICON(icon)).size(15).mt(1).flex_none().text_color(color))
      .child(v_flex().flex_1().min_w(0).gap(3)
        .child(div().text_size(12.5).font_semibold().text_color(t.foreground).child(b.title))
        .child(div().text_size(12).line_height(1.45).whitespace_normal().text_color(t.muted).child(b.detail)));
  }

  actionButton(t, it, a, i) {
    const primary = i === 0;
    const busy = this.acting?.uid === it.uid && (this.acting.id === a.id || (this.acting.id === "primary" && primary));
    const fg = primary ? t.solid_foreground : t.foreground;
    return h_flex()
      .id(`sa-act-${a.id}`)
      .min_h(primary ? 44 : 38)
      .px(12)
      .py(6)
      .gap(10)
      .items_center()
      .rounded(8)
      .cursor_pointer()
      .border_1()
      .border_color(primary ? t.solid : t.border)
      .bg(primary ? t.solid : t.raised)
      .hover((s) => (primary ? s.opacity(0.9) : s.bg(t.hover)))
      .on_click((_e, cx) => { this.invoke(a.id, cx, it.uid); this.input.focus(); })
      .child(busy
        ? svg(ICON("spinner")).size(14).flex_none().text_color(fg).spin(900)
        : svg(ICON(a.icon ?? "chevron-right")).size(14).flex_none().text_color(primary ? fg : t.muted))
      .child(v_flex().flex_1().min_w(0).gap(1)
        .child(div().truncate().text_size(12.5).font_medium().text_color(fg).child(busy ? "Checking…" : a.label))
        .when(Boolean(a.detail), (el) => el.child(div().whitespace_nowrap().overflow_hidden().text_ellipsis_start().text_size(11).text_color(primary ? tint(fg, 0.75) : t.dim).child(a.detail))))
      .child(h_flex().gap(4).flex_none()
        .when(primary, (el) => el.child(this.kbdOn(t, "⏎", primary)))
        .when(!primary && a.id === "background", (el) => el.child(this.kbdOn(t, "Ctrl ⏎", false)))
        .when(!primary && a.id !== "background", (el) => el.child(this.kbdOn(t, a.id === "split" ? "Alt S" : "Alt N", false))));
  }

  kbdOn(t, text, primary) {
    if (!primary) return this.kbd(t, text);
    return div().px(5).h(18).flex().items_center().rounded(4).border_1().border_color(tint(t.solid_foreground, 0.35))
      .text_size(10.5).text_color(t.solid_foreground).child(text);
  }

  actionsBlock(t, it, plan) {
    const parts = [];
    if (plan.banner) parts.push(this.banner(t, plan.banner));
    for (const n of plan.notes) parts.push(div().text_size(11.5).text_color(t.dim).child(n));
    if (plan.pending) {
      parts.push(h_flex().h(44).px(12).gap(10).items_center().rounded(8).border_1().border_color(t.border).bg(t.raised)
        .child(svg(ICON("spinner")).size(14).text_color(t.muted).spin(900))
        .child(div().text_size(12.5).text_color(t.muted).child("Checking how to resume…"))
        .child(div().flex_1())
        .child(this.kbd(t, "⏎")));
    }
    plan.actions.forEach((a, i) => parts.push(this.actionButton(t, it, a, i)));
    if (this.actionError && this.selUid === it.uid) {
      parts.push(this.banner(t, { tone: "error", title: "That didn't work", detail: this.actionError.message ?? String(this.actionError) }));
    }
    if (plan.launch) {
      parts.push(div().mt(2).p(10).rounded(7).bg(t.background).border_1().border_color(t.border)
        .font_family(settings().font_family ?? "monospace").text_size(11).line_height(1.45).text_color(t.muted).whitespace_normal()
        .child(plan.launch.command || plan.launch.argv.join(" ")));
    }
    return v_flex().gap(8).children(parts);
  }

  section(t, label, body) {
    return v_flex().gap(8)
      .child(div().text_size(10.5).font_semibold().text_color(t.dim).child(label.toUpperCase()))
      .child(body);
  }

  preview(t, it) {
    if (!it) {
      if (this.status === "pending") {
        const bar = (w, h) => div().h(h).w(w).rounded(4).bg(t.raised);
        return v_flex().flex_1().gap(12).p(22).loop("opacity", { from: 0.45, to: 1, period: 1600 })
          .child(bar(120, 18)).child(bar("70%", 20)).child(bar("90%", 10)).child(bar("80%", 10)).child(bar("60%", 10));
      }
      return v_flex().flex_1().items_center().justify_center().gap(6).text_color(t.dim).text_size(12)
        .child(svg(ICON("layers")).size(22).text_color(tint(t.dim, 0.6)))
        .child("Pick a session to see where it lives and how to get back to it.");
    }
    const plan = this.plan(it);
    const now = Date.now();
    const machineLabel = isLocalMachine(it.machine) ? "This computer" : it.machine;
    const live = plan.live;
    return v_flex().id("sa-preview").flex_1().min_h(0).overflow_y_scrollbar().px(22).py(18).gap(18)
      .child(v_flex().gap(10)
        .child(h_flex().gap(6).flex_wrap().children(this.statusBadges(t, it, plan)))
        .child(div().text_size(18).font_semibold().line_height(1.3).whitespace_normal().text_color(isTombstone(it) ? t.muted : t.foreground).child(displayTitle(it)))
        .child(h_flex().gap(6).text_size(12).text_color(t.muted).flex_wrap()
          .child(div().child(baseName(it.workspace || it.cwd) || "—"))
          .when(Boolean(it.model), (el) => el.child(div().text_color(t.dim).child("·")).child(div().child(it.model)))
          .child(div().text_color(t.dim).child("·"))
          .child(div().child(it.last_activity_ms ? `${relTime(it.last_activity_ms, now)} ago`.replace("now ago", "just now") : "no activity recorded"))))
      .when(Boolean(it.snippet && this.query.trim()), (el) => el.child(
        v_flex().gap(4).pl(12).py(8).pr(10).border_l(2).border_color(t.accent).bg(tint(t.accent, 0.06)).rounded(4)
          .child(div().text_size(10).font_semibold().text_color(t.accent).child("MATCH"))
          .child(div().text_size(12.5).line_height(1.5).whitespace_normal().text_color(t.foreground).child(it.snippet))))
      .when(Boolean(it.summary), (el) => el.child(this.section(t, "Summary",
        div().text_size(12.5).line_height(1.55).whitespace_normal().text_color(t.muted).child(it.summary))))
      .child(this.section(t, isTombstone(it) ? "Status" : "Open", this.actionsBlock(t, it, plan)))
      .child(this.section(t, "Details", v_flex().gap(7).children([
        this.metaRow(t, "Folder", tildify(it.cwd, home()), { path: true }),
        it.workspace_root && it.workspace_root !== it.cwd ? this.metaRow(t, "Workspace", tildify(it.workspace_root, home()), { path: true }) : null,
        this.metaRow(t, "Machine", machineLabel),
        this.metaRow(t, "Model", it.model),
        this.metaRow(t, "Last active", absTime(it.last_activity_ms, now)),
        ...sizeDetails(it).map(([label, value]) => this.metaRow(t, label, value, { color: value === "Unknown" ? t.dim : undefined })),
        live ? this.metaRow(t, "Running in", `${live.address}${live.space ? ` · ${live.space.name} › ${live.tab?.name ?? ""}` : ""}`, { color: t.working }) : null,
        this.metaRow(t, "Session", it.id || it.uid, { mono: true }),
      ].filter(Boolean))));
  }

  /** Narrow layouts: a strip under the list with the essentials and the primary action. */
  compactPreview(t, it) {
    if (!it) return null;
    const plan = this.plan(it);
    const a = plan.actions[0];
    return v_flex().flex_none().gap(8).px(14).py(10).border_t_1().border_color(t.border).bg(t.surface)
      .child(h_flex().gap(6).flex_wrap().children(this.statusBadges(t, it, plan))
        .child(div().flex_1().min_w(0).whitespace_nowrap().overflow_hidden().text_ellipsis_start().text_size(11.5).text_color(t.dim).child(tildify(it.cwd, home()))))
      .child(plan.banner
        ? div().text_size(12).text_color(t.muted).whitespace_normal().child(`${plan.banner.title}. ${plan.banner.detail}`)
        : a ? this.actionButton(t, it, a, 0)
        : plan.pending ? div().text_size(12).text_color(t.muted).child("Checking how to resume…") : div());
  }

  // ------------------------------------------------------------ frame

  // ------------------------------------------------------------ machine selector

  machineTone(t, state) {
    return state === "ready" ? t.working : state === "loading" ? t.done : t.blocked;
  }

  /** One machine in the selector menu; loading/unavailable ones are labeled and inert. */
  machineOption(t, m) {
    const on = m.name === this.machine;
    const ok = m.state === "ready";
    const label = m.state === "loading" ? "Loading…" : m.state === "unavailable" ? "Unavailable" : null;
    return h_flex().id(`sa-machine-${m.name ?? "local"}`).h(32).px(8).gap(8).items_center().rounded(6).text_size(12.5)
      .when(on, (el) => el.bg(t.raised))
      .when(ok, (el) => el.cursor_pointer().hover((s) => s.bg(t.hover)).on_click((_e, cx) => this.setMachine(m.name, cx)))
      .when(!ok, (el) => el.cursor_not_allowed().tooltip(`${m.name} isn't ready in Herdr`))
      .child(svg(ICON(m.name == null ? "monitor" : "server")).size(13).flex_none().text_color(ok ? t.muted : t.dim))
      .child(div().flex_1().min_w(0).truncate().text_color(ok ? t.foreground : t.dim).when(on, (d) => d.font_medium()).child(this.machineName(m.name)))
      .when(Boolean(label), (el) => el.child(h_flex().flex_none().gap(5).items_center().text_size(10.5).text_color(this.machineTone(t, m.state))
        .child(div().size(6).rounded(3).bg(this.machineTone(t, m.state)).when(m.state === "loading", (d) => d.loop("opacity", { from: 0.35, to: 1, period: 1400 })))
        .child(label)))
      .when(on && ok, (el) => el.child(svg(ICON("check")).size(13).flex_none().text_color(t.accent)));
  }

  /** A compact labeled chip naming the browsed machine; opens the machine menu. */
  machineChip(t, wide) {
    const state = this.machineState();
    const tone = this.machineTone(t, state);
    const trigger = h_flex().id("sa-machine").h(30).pl(8).pr(6).gap(6).items_center().rounded(8).flex_none().min_w(0)
      .max_w(wide ? 230 : 150).bg(t.surface).border_1().border_color(this.machineMenu ? t.accent : t.border)
      .cursor_pointer().hover((s) => s.bg(t.hover)).text_size(12)
      .tooltip(state === "ready" ? `Browsing sessions on ${this.machineName()}  (Alt M)` : `${this.machineName()} is ${state === "loading" ? "loading" : "unavailable"} in Herdr`)
      .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
      .on_click((_e, cx) => {
        // A press outside the open menu (this chip included) already closed it.
        if (Date.now() - (this.menuClosedAt ?? 0) < 300) return;
        this.machineMenu = !this.machineMenu;
        cx.notify();
      })
      .when(wide, (el) => el.child(div().flex_none().text_size(10).font_semibold().text_color(t.dim).child("MACHINE")))
      .child(div().size(6).flex_none().rounded(3).bg(tone).when(state === "loading", (d) => d.loop("opacity", { from: 0.35, to: 1, period: 1400 })))
      .child(div().min_w(0).truncate().text_color(state === "ready" ? t.foreground : t.muted).font_medium()
        .child(this.machine == null ? (wide ? "This computer" : "Local") : this.machine))
      .child(svg(ICON("chevron-down")).size(12).flex_none().text_color(t.dim));
    const list = this.machineList();
    return Popup.new("sa-machine-popup", trigger).anchor("top_right")
      .when(this.machineMenu, (el) => el.content(
        v_flex().w(240).p(4).gap(1).mt(4).rounded(10).border_1().border_color(t.border).bg(t.popover).shadow_lg().text_color(t.foreground)
          .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
          .on_mouse_down_out((_e, cx) => { if (this.machineMenu) { this.machineMenu = false; this.menuClosedAt = Date.now(); cx.notify(); } })
          .child(div().px(8).pt(4).pb(4).text_size(10.5).font_semibold().text_color(t.dim).child("BROWSE SESSIONS ON"))
          .children(list.map((m) => this.machineOption(t, m)))
          .when(list.length === 1, (d) => d.child(div().px(8).py(6).text_size(11).text_color(t.dim).whitespace_normal()
            .child("Machines connected in Herdr show up here.")))));
  }

  scopeControl(t) {
    const here = this.here();
    return h_flex().h(30).p(3).gap(2).rounded(8).bg(t.surface).border_1().border_color(t.border).flex_none()
      .children(SCOPES.map((s) => {
        const on = s.id === this.scope;
        const off = s.id === "here" && !here.cwd;
        return h_flex().id(`sa-scope-${s.id}`).h_full().px(10).gap(5).items_center().rounded(6)
          .text_size(12).cursor_pointer()
          .tooltip(s.id === "here" ? (here.cwd ? `Sessions in ${tildify(here.cwd, home())}` : here.reason) : s.hint)
          .when(on, (el) => el.bg(t.raised).border_1().border_color(t.input).text_color(t.foreground).font_medium())
          .when(!on, (el) => el.text_color(off ? t.dim : t.muted).hover((st) => st.bg(t.hover)))
          .on_click((_e, cx) => this.setScope(s.id, cx))
          .when(s.id === "live", (el) => el.child(div().size(6).rounded(3).bg(on ? t.working : tint(t.working, 0.5))))
          .child(s.label);
      }));
  }

  header(t, wide) {
    const here = this.scope === "here" ? this.here() : null;
    const count = this.status === "ready" ? `${this.items.length}${this.items.length >= 80 ? "+" : ""} session${this.items.length === 1 ? "" : "s"}` : null;
    const scopeText = here?.cwd ? `in ${tildify(here.cwd, home())}` : this.scope === "live" ? "running now" : this.query.trim() ? "by relevance" : "by recency";
    return h_flex().px(18).pt(16).pb(12).gap(12).items_center()
      .child(h_flex().size(30).flex_none().rounded(8).items_center().justify_center().bg(tint(t.accent, 0.16)).border_1().border_color(tint(t.accent, 0.35))
        .child(svg(ICON("layers")).size(16).text_color(t.accent)))
      .child(v_flex().flex_1().min_w(0).gap(1)
        .child(div().text_size(15).font_semibold().text_color(t.foreground).child("Session Finder"))
        .child(div().truncate().text_size(11.5).text_color(t.dim).child(count ? `${count} · ${scopeText}` : "fast-agent sessions, every folder")))
      .child(this.machineChip(t, wide))
      .child(this.scopeControl(t))
      .when(wide, (el) => el.child(div().id("sa-esc").px(6).py(2).rounded(5).text_size(11).text_color(t.dim).cursor_pointer()
        .hover((s) => s.bg(t.hover).text_color(t.foreground)).on_click(() => this.dismiss()).child("Esc")));
  }

  searchField(t) {
    return h_flex().mx(18).mb(12).h(40).flex_none().px(12).gap(10).items_center().rounded(10)
      .border_1().border_color(this.inputFocused ? t.accent : t.input).bg(t.background)
      .child(svg(ICON("search")).size(15).text_color(t.dim))
      .child(Input.new(this.input).flex_1().h_full().text_size(13).text_color(t.foreground))
      .when(this.loading, (el) => el.child(svg(ICON("spinner")).size(14).text_color(t.muted).spin(900)))
      .when(Boolean(this.query), (el) => el.child(div().id("sa-clear").px(4).rounded(4).cursor_pointer().text_color(t.dim)
        .hover((s) => s.text_color(t.foreground)).on_click((_e, cx) => { this.input.set_value(""); this.query = ""; this.search(cx, true); this.input.focus(); })
        .child(svg(ICON("x")).size(13).text_color(t.dim))));
  }

  footer(t, wide) {
    const hint = (keys, label) => h_flex().gap(5).items_center().flex_none().child(this.kbd(t, keys)).child(div().text_color(t.dim).child(label));
    return h_flex().h(36).flex_none().px(14).gap(14).items_center().border_t_1().border_color(t.border).bg(t.surface).text_size(11)
      .child(hint("↑↓", "move"))
      .child(hint("⏎", "open"))
      .when(wide, (el) => el.child(hint("Ctrl ⏎", "background")).child(hint("Alt T", "scope")).when(this.machineList().length > 1, (f) => f.child(hint("Alt M", "machine"))).child(hint("Ctrl R", "refresh")))
      .child(div().flex_1())
      .child(div().truncate().text_color(this.status === "error" ? t.blocked : t.dim)
        .child(this.status === "offline" || !this.machineReady() ? (this.machineState() === "loading" ? `connecting to ${this.machineName()}…` : `${this.machineName()} unavailable`) : this.status === "error" ? "bridge error" : this.loading ? "searching…" : this.machine == null ? "session-finder index" : `index on ${this.machine}`));
  }

  render() {
    const t = theme();
    const wide = (this.width ?? 1000) >= WIDE;
    const it = this.machineReady() ? this.selected() : null;
    const listW = Math.max(320, Math.min(460, Math.round((this.width ?? 1000) * 0.43)));
    const body = wide
      ? h_flex().w_full().flex_1().min_h(0).items_stretch().border_t_1().border_color(t.border)
        .child(v_flex().w(listW).flex_none().min_h(0).border_r_1().border_color(t.border).child(this.listBody(t)))
        .child(v_flex().flex_1().min_w(0).min_h(0).bg(t.surface).child(this.preview(t, it)))
      : v_flex().w_full().flex_1().min_h(0).border_t_1().border_color(t.border)
        .child(this.listBody(t))
        .when(Boolean(it), (el) => el.child(this.compactPreview(t, it)));

    const card = v_flex()
      .id("sa-card")
      .w_full()
      .max_w(1060)
      .h_full()
      .max_h(700)
      .min_h(0)
      .rounded(12)
      .border_1()
      .border_color(t.border)
      .bg(t.popover)
      .shadow_xl()
      .overflow_hidden()
      .text_color(t.foreground)
      .on_size_change((size, cx) => {
        const w = size.width / (settings().zoom ?? 1);
        if (w !== this.width) { this.width = w; cx.notify(); }
      })
      .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
      .child(this.header(t, wide))
      .child(this.searchField(t))
      .child(body)
      .child(this.footer(t, wide));

    // The dialog box is drawn by us (frame: none): a transparent area around the card;
    // pressing it closes, like pressing beside a popup.
    return v_flex()
      .id("root")
      .track_focus(this.handle)
      .on_key_down((e, cx) => this.onKey(e, cx))
      .size_full()
      .items_center()
      .on_mouse_down("left", () => this.dismiss())
      .child(card);
  }
}
