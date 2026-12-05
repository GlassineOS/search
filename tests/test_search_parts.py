# SPDX-License-Identifier: GPL-2.0-or-later
"""Smaller parts of the search service: schedules, identity, power, the models directory."""
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

import pytest

from glassine_search import errors
from glassine_search.identity import ProcResolver, app_id_from_cgroup
from glassine_search.model import ModelStore
from glassine_search.power import SystemPower, read_supplies
from glassine_search.schedule import PowerState, eligible, validate

NOON = datetime(2026, 3, 14, 12, 0)


def test_schedules():
    P = PowerState
    assert eligible("idle-or-charging", P(idle=True), NOON) and eligible("idle-or-charging", P(charging=True), NOON)
    assert not eligible("idle-or-charging", P(), NOON)
    assert eligible("idle", P(idle=True), NOON) and not eligible("idle", P(charging=True), NOON)
    assert eligible("charging", P(charging=True), NOON) and not eligible("charging", P(idle=True), NOON)
    assert eligible("now", P(), NOON)
    assert eligible("at:11:59", P(idle=True), NOON) and not eligible("at:12:01", P(idle=True), NOON)
    assert not eligible("at:11:00", P(), NOON)  # never on the battery in use
    for s in ("idle", "now", "at:00:00"):
        assert not eligible(s, P(idle=True, battery_low=True), NOON)  # low battery pauses all
        assert eligible(s, P(idle=True, battery_low=True, charging=True), NOON)
    for bad in ("", "at:25:00", "at:9:00", "sometimes"):
        with pytest.raises(errors.InvalidArgument):
            validate(bad)


def test_app_identity_from_what_the_session_records():
    assert app_id_from_cgroup("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                              "app-flatpak-org.example.Notes-4242.scope\n") == "org.example.Notes"
    assert app_id_from_cgroup("0::/user.slice/user@1000.service/app.slice/"
                              "app-glassine-org.glassine.Planner@a1b2.service") == "org.glassine.Planner"
    assert app_id_from_cgroup("0::/user.slice/app.slice/app-org.example.Plain-77.scope") == "org.example.Plain"
    assert app_id_from_cgroup("0::/user.slice/user-1000.slice/session-3.scope") is None  # a shell
    assert app_id_from_cgroup("0::/user.slice/user@1000.service/app.slice/"
                              "app-gnome-my\\x2dapp-1.scope") is None  # no reverse-DNS id
    assert app_id_from_cgroup("0::/app.slice/app-gnome-org.example.my\\x2dnotes-1.scope") == "org.example.my-notes"


def test_app_identity_from_the_glassine_launchers_groups():
    # the app's group is the last name of the path, in whichever priority group the app is
    leaf = "app-glassine-org.glassine.Planner-812.scope"
    for outer in ("", "/glassine-fg", "/glassine-bg", "/glassine-bg/frozen", "/session"):
        assert app_id_from_cgroup(f"0::{outer}/{leaf}\n") == "org.glassine.Planner", outer
    assert app_id_from_cgroup("0::/glassine-bg/app-glassine-org.example.my\\x2dnotes-7.scope\n") == "org.example.my-notes"
    # an app nobody started as one: only the priority group, or no group at all
    for cg in ("0::/glassine-bg", "0::/glassine-bg/frozen", "0::/glassine-fg", "0::/"):
        assert app_id_from_cgroup(cg + "\n") is None, cg
    # a desktop entry without a reverse-DNS name has a group, but no id a service takes
    assert app_id_from_cgroup("0::/glassine-fg/app-glassine-glassine\\x2dhome-300.scope\n") is None
    assert app_id_from_cgroup("0::/app-glassine-foot-41.scope\n") is None
    # only the last name counts: a process started inside an app's group by something else
    assert app_id_from_cgroup("0::/app-glassine-org.example.Outer-5.scope/inner\n") is None


def test_the_command_line_tool_starts_itself_as_its_own_app(tmp_path, monkeypatch):
    from glassine_search import cli
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    ran = []
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: ran.append((path, argv)))
    monkeypatch.delenv(cli.APP_RUN_TRIED, raising=False)
    # started in a terminal's group: again through the launch helper, under its own id
    (proc / "self" / "cgroup").write_text("0::/glassine-fg/app-glassine-foot-12.scope\n")
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    cli.start_as_app(["--json", "list"], proc)
    assert ran == [("/usr/bin/glassine-app-run", ["/usr/bin/glassine-app-run", "org.glassine.SearchCli",
                                                  sys.executable, "-m", "glassine_search.cli", "--json", "list"])]
    # the second start says so: never a third, whatever group it ended up in
    assert cli.os.environ[cli.APP_RUN_TRIED] == "1"
    cli.start_as_app(["list"], proc)
    assert len(ran) == 1
    # already its own app: runs in place
    monkeypatch.delenv(cli.APP_RUN_TRIED)
    (proc / "self" / "cgroup").write_text("0::/glassine-fg/app-glassine-org.glassine.SearchCli-13.scope\n")
    cli.start_as_app(["list"], proc)
    # another app's group is not its own
    (proc / "self" / "cgroup").write_text("0::/app-glassine-org.glassine.Planner-14.scope\n")
    cli.start_as_app(["list"], proc)
    assert len(ran) == 2 and ran[1][1][1] == "org.glassine.SearchCli"
    # a system without the launch helper: runs in place, as whatever the system says it is
    monkeypatch.delenv(cli.APP_RUN_TRIED)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    cli.start_as_app(["list"], proc)
    assert len(ran) == 2 and cli.APP_RUN_TRIED not in cli.os.environ


def test_proc_resolver(tmp_path):
    proc = tmp_path / "proc"
    (proc / "10" / "root").mkdir(parents=True)
    (proc / "10" / "root" / ".flatpak-info").write_text("[Application]\nname=org.example.Boxed\n")
    (proc / "10" / "cgroup").write_text("0::/user.slice/session-1.scope\n")
    (proc / "11").mkdir()
    (proc / "11" / "cgroup").write_text("0::/a/app-org.example.Scoped-9.scope\n")
    (proc / "12").mkdir()
    (proc / "12" / "cgroup").write_text("0::/a/session-1.scope\n")
    r = ProcResolver(proc)
    assert r.resolve(":1.1", 1000, 10) == "org.example.Boxed"
    assert r.resolve(":1.2", 1000, 11) == "org.example.Scoped"
    assert r.resolve(":1.3", 1000, 12) is None and r.resolve(":1.4", 1000, 99) is None


def test_power_from_sysfs(tmp_path, monkeypatch):
    def supply(name, **files):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        for k, v in files.items():
            (d / k).write_text(str(v))
    assert read_supplies(tmp_path / "none") == (True, False)  # no battery: on mains
    supply("BAT0", type="Battery", status="Discharging", capacity=10)
    assert read_supplies(tmp_path) == (False, True)
    supply("BAT0", type="Battery", status="Discharging", capacity=80)
    assert read_supplies(tmp_path) == (False, False)
    supply("AC", type="Mains", online=1)
    assert read_supplies(tmp_path) == (True, False)
    p = SystemPower(tmp_path, idle=lambda: True, ttl=0)
    assert p() == PowerState(idle=True, charging=True, battery_low=False)
    monkeypatch.setenv("GLASSINE_SEARCH_POWER", "low,idle")
    assert p() == PowerState(idle=True, charging=False, battery_low=True)


def write_model(root: Path, id_, generation):
    d = root / id_
    d.mkdir(parents=True)
    (d / "model.json").write_text(json.dumps({"id": id_, "generation": generation, "dims": 4, "languages": ["en", "de"],
                                              "files": {"model": "m.onnx", "tokenizer": "t.json"}}))
    return d


def test_the_models_directory(tmp_path):
    ms = ModelStore(tmp_path / "models")
    assert ms.current_id() is None and ms.describe()["installed"] == []
    write_model(tmp_path / "models", "alpha", 1)
    write_model(tmp_path / "models", "beta", 2)
    (tmp_path / "models" / "stray").mkdir()
    bad = write_model(tmp_path / "models", "wrongname", 3)
    (bad / "model.json").write_text(json.dumps({"id": "other", "generation": 9}))
    assert ms.installed_ids() == ["alpha", "beta"]
    assert ms.current_id() == "beta"
    assert ms.describe()["languages"] == ["en", "de"]
    with pytest.raises(errors.ModelUnavailable) as e:
        ms.get("gamma")
    assert "not installed" in str(e.value)


def tiny_onnx_model(root: Path, **manifest):
    """A real ONNX file and tokenizer, tiny: the embedding of a token is its row of a table."""
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    from tokenizers import Tokenizer, models, pre_tokenizers

    words = ["[UNK]", "query:", "garden", "train", "bread", "garten"]
    table = np.array([[0, 0, 0, 1], [0, 0, 1, 0], [1, 0, 0, 0], [0, 1, 0, 0], [0, 0.5, 0.5, 0], [1, 0, 0, 0]], np.float32)
    g = helper.make_graph(
        [helper.make_node("Gather", ["table", "input_ids"], ["last_hidden_state"])], "tiny",
        [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["b", "t"]),
         helper.make_tensor_value_info("attention_mask", TensorProto.INT64, ["b", "t"])],
        [helper.make_tensor_value_info("last_hidden_state", TensorProto.FLOAT, ["b", "t", 4])],
        [numpy_helper.from_array(table, "table")])
    m = helper.make_model(g, opset_imports=[helper.make_opsetid("", 13)])
    m.ir_version = 8
    d = root / "tiny"
    d.mkdir(parents=True)
    onnx.save(m, str(d / "m.onnx"))
    tok = Tokenizer(models.WordLevel({w: i for i, w in enumerate(words)}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    tok.save(str(d / "t.json"))
    man = {"id": "tiny", "generation": 1, "type": "onnx", "dims": 4, "languages": ["en", "de"],
           "files": {"model": "m.onnx", "tokenizer": "t.json"}, "max_length": 16, **manifest}
    man["sizes"] = {n: (d / n).stat().st_size for n in man["files"].values()}
    (d / "model.json").write_text(json.dumps(man))
    return d


def test_the_onnx_backend_pools_prefixes_and_normalises(tmp_path):
    pytest.importorskip("onnx")
    tiny_onnx_model(tmp_path, pooling="mean", query_prefix="query: ", document_prefix="", part_chars=123)
    ms = ModelStore(tmp_path)
    emb = ms.get("tiny")
    assert emb.dims == 4 and emb.max_chars == 123 and ms.loaded_ids() == ["tiny"]
    v = emb.embed(["garden train", "bread", "garden garten"], "document")
    assert np.allclose(np.linalg.norm(v, axis=1), 1, atol=1e-5)
    assert np.allclose(v[0], np.array([1, 1, 0, 0]) / np.sqrt(2), atol=1e-5)
    assert np.allclose(v[1], np.array([0, 1, 1, 0]) / np.sqrt(2), atol=1e-5)
    assert np.allclose(v[2], [1, 0, 0, 0], atol=1e-5)  # the German word is the same meaning
    q = emb.embed(["garden"], "query")  # the prefix token "query:" joins the mean
    assert np.allclose(q[0], np.array([1, 0, 1, 0]) / np.sqrt(2), atol=1e-5)
    tiny_onnx_model(tmp_path / "cls", pooling="cls")
    assert np.allclose(ModelStore(tmp_path / "cls").get("tiny").embed(["bread garden"], "document")[0],
                       [0, 0.7071068, 0.7071068, 0], atol=1e-5)


def test_a_damaged_model_file_is_refused_plainly(tmp_path):
    pytest.importorskip("onnx")
    d = tiny_onnx_model(tmp_path)
    (d / "m.onnx").write_bytes((d / "m.onnx").read_bytes() + b"x")
    with pytest.raises(errors.ModelUnavailable) as e:
        ModelStore(tmp_path).get("tiny")
    assert "cannot be loaded" in str(e.value) or "size" in str(e.value)


def test_idle_models_are_freed(tmp_path):
    pytest.importorskip("onnx")
    tiny_onnx_model(tmp_path)
    t = [0.0]
    ms = ModelStore(tmp_path, idle_free_s=60, clock=lambda: t[0])
    ms.get("tiny")
    t[0] = 59
    assert ms.release_idle() == 0 and ms.loaded_ids() == ["tiny"]
    t[0] = 120
    assert ms.release_idle() == 1 and ms.loaded_ids() == []
    assert ms.get("tiny").dims == 4  # loaded again when work needs it
