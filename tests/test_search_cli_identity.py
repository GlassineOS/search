# SPDX-License-Identifier: GPL-2.0-or-later
"""The CLI identifies itself by running in its own systemd app scope (FR-032/FR-033)."""
import pytest

from glassine_search import cli
from glassine_search.identity import app_id_from_cgroup

IN = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-glassine-org.glassine.SearchCli-42.scope\\n"
OUT = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-Terminal-1.scope\\n"
OTHER = "0::/user.slice/user@1000.service/app.slice/app-glassine-org.example.Alpha-7.scope\\n"


def cg(tmp_path, text):
    p = tmp_path / "cgroup"
    p.write_text(text.replace("\\n", "\n"))
    return p


def test_unit_name_maps_to_the_cli_app_id():
    assert app_id_from_cgroup(IN.replace("\\n", "\n")) == cli.CLI_APP_ID


def test_in_scope_continues(tmp_path):
    assert cli.ensure_identity(["list"], cgroup=cg(tmp_path, IN)) is None


@pytest.mark.parametrize("text", [OUT, OTHER, ""])
def test_outside_scope_reexecs_in_a_scope(tmp_path, text):
    calls = []
    rc = cli.ensure_identity(["--json", "list"], cgroup=cg(tmp_path, text),
                             execve=lambda *a: calls.append(a), which=lambda n: "/bin/systemd-run",
                             environ={})
    assert rc == 3  # the fake execve returns; a real one never does
    (run, cmd, env), = calls
    assert run == "/bin/systemd-run" and cmd[:4] == [run, "--user", "--scope", "--quiet"]
    unit = next(c for c in cmd if c.startswith("--unit="))[7:]
    assert app_id_from_cgroup(f"0::/app.slice/{unit}\n") == cli.CLI_APP_ID
    assert cmd[-2:] == ["--json", "list"]
    assert env[cli._SCOPE_MARK] == "1"


def test_no_systemd_run_is_an_error_not_fail_open(tmp_path, capsys):
    called = []
    rc = cli.ensure_identity(["list"], cgroup=cg(tmp_path, OUT), execve=lambda *a: called.append(a),
                             which=lambda n: None, environ={})
    assert rc == 3 and not called
    assert "systemd-run not found" in capsys.readouterr().err


def test_exec_failure_is_an_error(tmp_path, capsys):
    def boom(*a):
        raise OSError(2, "No such file or directory")
    rc = cli.ensure_identity(["list"], cgroup=cg(tmp_path, OUT), execve=boom,
                             which=lambda n: "/x", environ={})
    assert rc == 3 and "cannot start systemd-run" in capsys.readouterr().err


def test_no_loop_when_the_scope_did_not_take(tmp_path, capsys):
    called = []
    rc = cli.ensure_identity(["list"], cgroup=cg(tmp_path, OUT), execve=lambda *a: called.append(a),
                             which=lambda n: "/x", environ={cli._SCOPE_MARK: "1"})
    assert rc == 3 and not called


def test_main_stops_when_unidentified(monkeypatch):
    monkeypatch.setattr(cli, "ensure_identity", lambda argv: 3)
    monkeypatch.setattr(cli, "open_dbus_connection", lambda **k: pytest.fail("connected unidentified"))
    assert cli.main(["list"]) == 3
