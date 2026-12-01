// Route bridge calls through the Herdr connection, not a separate SSH path.
import { isMachineReady } from "./logic.js";

// Resolve HOME and FAST_AGENT_HOME on the selected machine, not in the UI process.
const REMOTE_BRIDGE = `
import json
import os
from pathlib import Path
import runpy
import sys

home = Path(os.environ.get("FAST_AGENT_HOME") or Path.home() / ".fast-agent").expanduser()
bridge = home / "plugins" / "session-finder" / "finder_bridge.py"
if not bridge.is_file():
    print(json.dumps({"version": 1, "error": {
        "code": "bridge_missing",
        "message": "Install Session Finder 0.4.0 or newer on this machine."
    }}))
    raise SystemExit(2)
sys.dont_write_bytecode = True
sys.argv = [str(bridge), *sys.argv[1:]]
runpy.run_path(str(bridge), run_name="__main__")
`.trim();

export function bridgeRequest(localBridge, args, machine, machineList) {
  if (machine === undefined || !isMachineReady(machine, machineList)) {
    return {
      ok: false,
      error: {
        code: "machine_unavailable",
        message: `${machine || "The selected machine"} is not ready in Herdr. Reconnect it and try again.`,
      },
    };
  }
  return {
    ok: true,
    argv: machine == null ? [localBridge, ...args] : ["-c", REMOTE_BRIDGE, ...args],
  };
}

// Each backend sees its own machine as "local". The UI owns the Herdr alias.
// A record copied into that backend's index from elsewhere is not that host's history.
export function bindBridgeResult(result, machine) {
  if (!result.ok || machine == null) return result;
  const data = result.data;
  const bind = (item) => item?.machine === "local" ? { ...item, machine } : null;
  if (Array.isArray(data.items)) {
    return { ok: true, data: { ...data, items: data.items.map(bind).filter(Boolean) } };
  }
  const item = bind(data.item);
  if (!item) {
    return {
      ok: false,
      error: { code: "machine_mismatch", message: "This session does not belong to the selected machine." },
    };
  }
  return { ok: true, data: { ...data, item } };
}
