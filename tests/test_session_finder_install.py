"""Install and command contract checks, with no writes to a real Herdr home."""

import asyncio
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "session-finder"
spec = importlib.util.spec_from_file_location("finder_install_test", PLUGIN / "session_finder.py")
assert spec is not None and spec.loader is not None
finder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(finder)
installer = finder.herdr_install


def test_app_home_follows_herdr_precedence(tmp_path):
    with patch.dict(os.environ, {"HERDR_APP_HOME": str(tmp_path / "custom"), "XDG_CONFIG_HOME": str(tmp_path)}):
        assert installer.app_home() == tmp_path / "custom"
    with patch.dict(os.environ, {"HERDR_APP_HOME": "", "XDG_CONFIG_HOME": str(tmp_path)}):
        assert installer.app_home() == tmp_path / "herdr-app"


def test_install_and_idempotence(tmp_path):
    target = tmp_path / "mods/session-finder"

    def validate(argv, **kwargs):
        assert argv[:2] == ["/fake/herdr-app", "check"]
        assert not target.exists()
        staging = Path(argv[2])
        assert (staging / "main.js").is_file()
        (staging / "gpui-kit.d.ts").write_text("generated")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with (
        patch.dict(os.environ, {"HERDR_APP_HOME": str(tmp_path)}),
        patch.object(installer.shutil, "which", return_value="/fake/herdr-app"),
        patch.object(installer.subprocess, "run", side_effect=validate) as check,
    ):
        assert "Installed the Session Finder mod" in installer.install(PLUGIN)
        assert "already installed" in installer.install(PLUGIN)
        assert check.call_count == 1
    assert sorted(p.name for p in target.iterdir()) == sorted(installer._FILES)
    setting = (target / "settings.js").read_text().split(" = ")[1].strip().rstrip(";")
    assert json.loads(setting) == str(PLUGIN / "finder_bridge.py")
    assert not (tmp_path / "keys.json").exists()
    assert not (tmp_path / "layouts").exists()


def test_existing_custom_mod_is_not_replaced(tmp_path):
    target = tmp_path / "mods/session-finder"
    target.mkdir(parents=True)
    custom = target / "settings.js"
    custom.write_text("my config")
    with (
        patch.dict(os.environ, {"HERDR_APP_HOME": str(tmp_path)}),
        patch.object(installer.subprocess, "run") as check,
    ):
        assert "Left it unchanged" in installer.install(PLUGIN)
        check.assert_not_called()
    assert custom.read_text() == "my config"


def test_failed_validation_leaves_no_mod(tmp_path):
    argv = ["/fake/herdr-app", "check"]
    bad = subprocess.CompletedProcess(argv, 1, "", "requires newer Herdr")
    with (
        patch.dict(os.environ, {"HERDR_APP_HOME": str(tmp_path)}),
        patch.object(installer.shutil, "which", return_value=argv[0]),
        patch.object(installer.subprocess, "run", return_value=bad),
    ):
        assert "requires newer Herdr" in installer.install(PLUGIN)
    assert list((tmp_path / "mods").iterdir()) == []


def test_missing_app_does_not_write_config(tmp_path):
    home = tmp_path / "not-created"
    with (
        patch.dict(os.environ, {"HERDR_APP_HOME": str(home)}),
        patch.object(installer.shutil, "which", return_value=None),
    ):
        assert "on the machine that runs the Herdr window" in installer.install(PLUGIN)
    assert not home.exists()


def test_slash_command_and_completion():
    with patch.object(installer, "install", return_value="Installed test mod") as install:
        ctx = SimpleNamespace(arguments="herdr-plugin", is_tui=False)
        assert asyncio.run(finder.sessions_command(ctx)).message == "Installed test mod"
        ctx.arguments = "herdr-plugin --bogus"
        assert asyncio.run(finder.sessions_command(ctx)).message == "Usage: /session herdr-plugin"
        install.assert_called_once_with(PLUGIN)
    ctx = SimpleNamespace(completed_tokens=(), current_token="herdr")
    assert [item.value for item in asyncio.run(finder.complete_sessions(ctx))] == ["herdr-plugin"]


def test_wsl_interop_discovers_windows_app_and_writes_bridge_path(tmp_path):
    win_home = tmp_path / "mnt" / "c" / "Users" / "alice" / ".config" / "herdr-app"
    win_home.mkdir(parents=True)
    fake_exe = "/mnt/c/Users/alice/AppData/Local/Programs/herdr-app/herdr-app.exe"

    def fake_which(name):
        if name == "herdr-app":
            return None
        if name == "herdr-app.exe":
            return fake_exe
        if name == "wslpath":
            return "/usr/bin/wslpath"
        return None

    seen_calls = []

    def fake_run(argv, **kwargs):
        seen_calls.append(argv)
        if argv[0] == "/usr/bin/wslpath":
            return subprocess.CompletedProcess(argv, 0, "C:\\Users\\alice\\.config\\herdr-app\\staged\n", "")
        assert argv == [fake_exe, "check", "C:\\Users\\alice\\.config\\herdr-app\\staged"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    with (
        patch.dict(os.environ, {"HERDR_APP_HOME": "", "XDG_CONFIG_HOME": ""}),
        patch.object(installer, "_is_wsl", return_value=True),
        patch.object(installer, "_wsl_windows_app_home", return_value=win_home),
        patch.object(installer.shutil, "which", side_effect=fake_which),
        patch.object(installer.subprocess, "run", side_effect=fake_run),
    ):
        assert installer.app_home() == win_home
        msg = installer.install(PLUGIN)
        assert "Installed the Session Finder mod" in msg
        assert "already installed" in installer.install(PLUGIN)

    target = win_home / "mods" / "session-finder"
    assert sorted(p.name for p in target.iterdir()) == sorted(installer._FILES)
    setting = (target / "settings.js").read_text().split(" = ")[1].strip().rstrip(";")
    assert json.loads(setting) == str(PLUGIN / "finder_bridge.py")
    assert len(seen_calls) == 2
