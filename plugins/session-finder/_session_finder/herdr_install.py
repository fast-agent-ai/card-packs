"""Install the bundled Herdr overlay into this machine's app configuration."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_MOD_NAME = "session-finder"
# Herdr discovers a view by main.js, so publish that file last.
_FILES = ("logic.js", "machine_bridge.js", "settings.js", "mod.json", "main.js")


def _is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in os.uname().release.lower()
    except AttributeError:
        return False


def _herdr_app_binary() -> str | None:
    return shutil.which("herdr-app") or (shutil.which("herdr-app.exe") if _is_wsl() else None)


def _wsl_windows_app_home(herdr_exe: str | None) -> Path | None:
    if not herdr_exe:
        return None
    parts = Path(herdr_exe).parts
    # Typical per-user install: /mnt/<drive>/Users/<winuser>/AppData/.../herdr-app.exe
    if len(parts) >= 5 and parts[0] == "/" and parts[1] == "mnt" and parts[3].lower() == "users":
        candidate = Path(parts[0], parts[1], parts[2], parts[3], parts[4], ".config", "herdr-app")
        if candidate.is_dir():
            return candidate
    return None


def _is_wsl_windows_binary(herdr: str | None) -> bool:
    return bool(herdr) and _is_wsl() and herdr.lower().endswith(".exe")


def _check_path_for_binary(herdr: str, path: Path) -> str:
    resolved = str(path.resolve())
    if _is_wsl_windows_binary(herdr):
        wslpath = shutil.which("wslpath")
        if wslpath:
            conv = subprocess.run(
                [wslpath, "-w", resolved],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if conv.returncode == 0 and conv.stdout.strip():
                return conv.stdout.strip()
    return resolved


def app_home() -> Path:
    if override := os.environ.get("HERDR_APP_HOME"):
        return Path(override).expanduser()
    if config := os.environ.get("XDG_CONFIG_HOME"):
        return Path(config).expanduser() / "herdr-app"
    if _is_wsl() and shutil.which("herdr-app") is None:
        if win_home := _wsl_windows_app_home(shutil.which("herdr-app.exe")):
            return win_home
    return Path.home() / ".config" / "herdr-app"


def _expected_files(plugin_dir: Path, *, force_bridge_path: bool = False) -> dict[str, bytes]:
    bundle = plugin_dir / "herdr-mod" / _MOD_NAME
    files = {name: (bundle / name).read_bytes() for name in _FILES}
    bridge = (plugin_dir / "finder_bridge.py").resolve(strict=True)
    default = Path.home() / ".fast-agent" / "plugins" / _MOD_NAME / "finder_bridge.py"
    if force_bridge_path or bridge != default:
        files["settings.js"] = (
            "// Bridge from the fast-agent installation that installed this mod.\n"
            f"export const bridgePath = {json.dumps(str(bridge))};\n"
        ).encode()
    return files


def install(plugin_dir: Path) -> str:
    herdr = _herdr_app_binary()
    force_bridge = _is_wsl_windows_binary(herdr)
    target = app_home() / "mods" / _MOD_NAME
    launch_hint = "Open Session Finder from Herdr’s command palette."
    if target.exists() or target.is_symlink():
        try:
            unchanged = not target.is_symlink() and all(
                not (target / name).is_symlink() and (target / name).read_bytes() == data
                for name, data in _expected_files(plugin_dir, force_bridge_path=force_bridge).items()
            )
        except OSError:
            unchanged = False
        if unchanged:
            return f"Session Finder is already installed at {target}. {launch_hint}"
        return (
            f"A Session Finder mod already exists at {target}. Left it unchanged. "
            "To install the bundled copy, back up and move the existing folder, then rerun this command."
        )

    if not herdr:
        return (
            "Herdr App is not on PATH on this machine. "
            "Run /session herdr-plugin on the machine that runs the Herdr window."
        )

    try:
        files = _expected_files(plugin_dir, force_bridge_path=force_bridge)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".session-finder-", dir=target.parent) as tmp:
            # Use separate staging folders so generated editor files from `check` stay out of the install.
            check_dir = Path(tmp) / _MOD_NAME
            check_dir.mkdir()
            for name, data in files.items():
                (check_dir / name).write_bytes(data)
            check_target = _check_path_for_binary(herdr, check_dir)
            result = subprocess.run(
                [herdr, "check", check_target],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if result.returncode != 0:
                output = (result.stderr.strip() or result.stdout.strip())[-1200:]
                return f"Herdr App could not validate the bundled mod; nothing installed. {output}".rstrip()

            # Reserve the name exclusively. Herdr discovers the view after its
            # manifest and imports are in place.
            try:
                target.mkdir()
            except FileExistsError:
                return f"A Session Finder mod appeared at {target}. Left it unchanged."
            written: list[Path] = []
            try:
                for name, data in files.items():
                    dest = target / name
                    if name == "main.js":
                        staged_main = Path(tmp) / name
                        staged_main.write_bytes(data)
                        staged_main.rename(dest)
                        written.append(dest)
                    else:
                        with dest.open("xb") as stream:
                            written.append(dest)
                            stream.write(data)
            except OSError:
                for dest in reversed(written):
                    dest.unlink(missing_ok=True)
                if not any(target.iterdir()):
                    target.rmdir()
                raise
    except subprocess.TimeoutExpired:
        return "Herdr App validation timed out; nothing installed."
    except OSError as exc:
        return f"Could not install the Session Finder mod: {exc}"

    return f"Installed the Session Finder mod at {target}. {launch_hint}"
