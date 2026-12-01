import { strict as assert } from "node:assert";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import {
  bindBridgeResult, bridgeRequest,
} from "../plugins/session-finder/herdr-mod/session-finder/machine_bridge.js";

const host = "workstation-remote";
const machineList = [{ name: host, layout: "ready" }, { name: "offline", layout: "unavailable" }];
const localPath = "/local checkout/finder_bridge.py";

test("only an exactly matched, ready Herdr machine gets a remote bridge command", () => {
  assert.deepEqual(bridgeRequest(localPath, ["search"], null, []), {
    ok: true, argv: [localPath, "search"],
  });
  for (const on of ["offline", "unknown", "WORKSTATION-REMOTE", "", false, undefined]) {
    const result = bridgeRequest(localPath, ["search"], on, machineList);
    assert.equal(result.ok, false);
    assert.equal(result.error.code, "machine_unavailable");
    assert.equal(result.argv, undefined);
  }

  const query = "--query=-raw quotes ; and $HOME";
  const request = bridgeRequest(localPath, ["search", query], host, machineList);
  assert.equal(request.ok, true);
  assert.equal(request.argv[0], "-c");
  assert.deepEqual(request.argv.slice(2), ["search", query]);
  assert.ok(!request.argv.join(" ").includes(localPath));
});

test("remote bootstrap resolves the remote fast-agent home and preserves argv", () => {
  const remoteHome = mkdtempSync(join(tmpdir(), "finder machine "));
  try {
    const argv = bridgeRequest(localPath, ["search", "--query=hello ;"], host, machineList).argv;
    const env = { ...process.env, FAST_AGENT_HOME: remoteHome, PYTHONDONTWRITEBYTECODE: "1" };
    const exec = () => spawnSync("python3", argv, { env, encoding: "utf8" });
    const missing = exec();
    assert.equal(missing.status, 2, missing.stderr);
    assert.equal(JSON.parse(missing.stdout).error.code, "bridge_missing");

    const plugin = join(remoteHome, "plugins", "session-finder");
    mkdirSync(plugin, { recursive: true });
    writeFileSync(join(plugin, "finder_bridge.py"), "import json, sys\nprint(json.dumps(sys.argv))\n");
    const ready = exec();
    assert.equal(ready.status, 0, ready.stderr);
    assert.deepEqual(JSON.parse(ready.stdout), [
      join(plugin, "finder_bridge.py"), "search", "--query=hello ;",
    ]);
  } finally {
    rmSync(remoteHome, { recursive: true, force: true });
  }
});

test("remote results may only represent the queried host's own history", () => {
  const item = { uid: "same-uid", machine: "local", live_terminal: { terminal_id: "t1" } };
  const foreign = { uid: "foreign", machine: "other-host" };
  const payload = { ok: true, data: { version: 1, items: [item, foreign] } };
  assert.equal(bindBridgeResult(payload, null), payload);
  assert.deepEqual(bindBridgeResult(payload, host).data.items, [{ ...item, machine: host }]);
  assert.equal(item.machine, "local");
  assert.equal(bindBridgeResult({ ok: true, data: { item: foreign } }, host).error.code, "machine_mismatch");
  const launch = { cwd: "/remote only", argv: ["fast-agent", "go", "--resume", "session"] };
  assert.deepEqual(bindBridgeResult({ ok: true, data: { item, launch } }, host).data, {
    item: { ...item, machine: host }, launch,
  });
});
