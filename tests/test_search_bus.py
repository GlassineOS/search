# SPDX-License-Identifier: GPL-2.0-or-later
"""The service on a private session bus (dbus-daemon): interface, identity, errors, CLI.

Needs `dbus-daemon` (apt: dbus-daemon): the tests fail, not skip, when it is missing.
"""
import json
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call, new_method_return
from jeepney.io.blocking import open_dbus_connection
from search_helpers import StandIn, doc
from search_helpers import World  # noqa: F401  (fixtures below build their own engine)

from glassine_search import ADMIN_IFACE, BUS_NAME, IFACE, OBJECT_PATH, cli
from glassine_search.engine import Engine
from glassine_search.identity import Resolver
from glassine_search.model import ModelStore
from glassine_search.schedule import PowerState
from glassine_search.service import XML_PATH, Service

A, B, SETTINGS = "org.example.Alpha", "org.example.Beta", "org.glassine.Settings"
ERR = "org.glassine.Search1.Error."


@pytest.fixture(autouse=True)
def _cli_already_identified(monkeypatch):
    """The bus tests inject the identity themselves; the scope re-exec has its own tests."""
    monkeypatch.setattr(cli, "ensure_identity", lambda argv: None)


class BusError(Exception):
    def __init__(self, name, text):
        super().__init__(f"{name}: {text}")
        self.name, self.text = name, text


@pytest.fixture(scope="module")
def bus_address():
    assert shutil.which("dbus-daemon"), "dbus-daemon is required for the bus tests (apt install dbus-daemon)"
    p = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                         stdout=subprocess.PIPE, text=True)
    addr = p.stdout.readline().strip()
    assert addr, "dbus-daemon did not start"
    yield addr
    p.terminate()
    p.wait(timeout=5)


class MapResolver(Resolver):
    """The test's identity: what the 'system' knows about each connection (service side)."""

    def __init__(self):
        self.apps: dict[str, str] = {}

    def resolve(self, sender, uid, pid):
        return self.apps.get(sender)


class Client:
    def __init__(self, address, resolver, app=None):
        self.conn = open_dbus_connection(bus=address)
        resolver.apps.pop(self.conn.unique_name, None)
        if app:
            resolver.apps[self.conn.unique_name] = app
        self.app = app

    def call(self, iface, member, sig="", body=(), timeout=15.0):
        msg = new_method_call(DBusAddress(OBJECT_PATH, bus_name=BUS_NAME, interface=iface), member, sig, body)
        r = self.conn.send_and_get_reply(msg, timeout=timeout)
        if r.header.message_type == MessageType.error:
            raise BusError(r.header.fields[HeaderFields.error_name], r.body[0] if r.body else "")
        return r.body

    def api(self, member, sig="", body=()):
        return self.call(IFACE, member, sig, body)

    def admin(self, member, sig="", body=()):
        return self.call(ADMIN_IFACE, member, sig, body)

    def close(self):
        self.conn.close()


class Env:
    pass


@pytest.fixture
def env(bus_address, tmp_path):
    e = Env()
    e.address = bus_address
    e.models = ModelStore(tmp_path / "none")
    e.embedder = StandIn("standin-1")
    e.models.register(e.embedder, 1)
    e.power = PowerState(idle=True)
    e.resolver = MapResolver()
    e.engine = Engine(tmp_path / "root", e.models, power=lambda: e.power, yield_after_query_s=0.0)
    e.svc = Service(e.engine, bus=bus_address, resolver=e.resolver, admin_apps=(SETTINGS,),
                    poll_s=0.05, recheck_models_s=0.1, idle_exit_s=1e9)
    e.svc.start()
    e.thread = threading.Thread(target=e.svc.serve, daemon=True)
    e.thread.start()
    e.clients = []

    def client(app=None):
        c = Client(bus_address, e.resolver, app)
        e.clients.append(c)
        return c
    e.client = client
    yield e
    for c in e.clients:
        c.close()
    e.svc.stop()
    e.thread.join(timeout=5)
    e.engine.stop()


def wait_read(c, name, n, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        (st,) = c.api("IndexState", "s", (name,))
        if st["read"][1] == n and st["waiting"][1] == 0:
            return st
        time.sleep(0.05)
    raise AssertionError(f"not read in time: {st}")


def D(id_, text, lang="en", **meta):
    def v(x):
        return ("b", x) if isinstance(x, bool) else ("x", x) if isinstance(x, int) else ("d", x) if isinstance(x, float) else ("s", x)
    return (id_, text, lang, {k: v(x) for k, x in meta.items()})


# ---------------------------------------------------------------- the written interface
def _iface_table(root):
    out = {}
    for i in root.findall("interface"):
        ms = {}
        for m in i.findall("method"):
            ins = "".join(a.get("type") for a in m.findall("arg") if a.get("direction") == "in")
            outs = "".join(a.get("type") for a in m.findall("arg") if a.get("direction") == "out")
            ms[m.get("name")] = (ins, outs)
        out[i.get("name")] = ms
    return out


def test_the_xml_is_the_interface_the_service_implements(env):
    declared = _iface_table(ET.parse(XML_PATH).getroot())
    implemented = {i: {m: (v[0], v[1]) for m, v in ms.items()} for i, ms in env.svc.methods.items()}
    assert declared == implemented
    client = ET.parse(XML_PATH.with_name("org.glassine.Search1.Client.xml")).getroot()
    assert _iface_table(client) == {"org.glassine.Search1.Client": {"ResubmitRequested": ("ss", "")}}
    # and the bus serves it (Introspect)
    c = env.client(A)
    r = c.call("org.freedesktop.DBus.Introspectable", "Introspect")
    assert _iface_table(ET.fromstring(r[0][r[0].index("<node"):])) == declared


# ---------------------------------------------------------------- one app, the whole way
def test_an_app_searches_its_own_data(env):
    a = env.client(A)
    assert a.api("GetModel")[0]["current"] == ("s", "standin-1")
    limits = a.api("GetLimits")[0]
    assert limits["max_batch_documents"] == ("x", 500) and limits["interface_version"] == ("x", 1)
    a.api("MakeCollection", "ss", ("notes", ""))
    a.api("MakeCollection", "ss", ("notes", ""))  # again: nothing changes
    assert a.api("ListCollections")[0] == ["notes"]
    docs = [D("g1", "the garden in winter", "en", day="2026-01-05", n=3, ok=True),
            D("t1", "a train along the river", "en", day="2026-02-10", n=7, score=1.5),
            D("g2", "Der Garten im Schnee", "de", day="2026-03-01", n=9)]
    (res,) = a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", docs, {}))
    assert res == {"accepted": ("x", 3), "skipped": ("x", 0)}
    wait_read(a, "notes", 3)
    results, state = a.api("Query", "ssua{sv}", ("notes", "Garten", 2, {}))
    assert {r[0] for r in results} == {"g1", "g2"}
    assert results[0][2]["day"][0] == "s" and state["model"] == ("s", "standin-1")
    assert state["read"] == ("x", 3)
    # metadata of each type survives; range filters over the bus
    byid = {r[0]: r[2] for r in a.api("Query", "ssua{sv}", ("notes", "garden train", 10, {}))[0]}
    assert byid["g1"] == {"day": ("s", "2026-01-05"), "n": ("x", 3), "ok": ("b", True)}
    assert byid["t1"]["score"] == ("d", 1.5)
    flt = {"n": ("a{sv}", {"gte": ("x", 5)}), "day": ("a{sv}", {"lte": ("s", "2026-02-28")})}
    assert [r[0] for r in a.api("Query", "ssua{sv}", ("notes", "garden train", 10, flt))[0]] == ["t1"]
    assert [r[0] for r in a.api("Query", "ssua{sv}", ("notes", "garden train", 10, {"ok": ("b", True)}))[0]] == ["g1"]
    assert a.api("RemoveDocuments", "sas", ("notes", ["g1", "nope"]))[0] == 1
    assert "g1" not in [r[0] for r in a.api("Query", "ssua{sv}", ("notes", "garden", 10, {}))[0]]
    a.api("SetSchedule", "ssb", ("notes", "charging", False))
    a.api("RemoveCollection", "s", ("notes",))
    assert a.api("ListCollections")[0] == []


def test_failures_are_named_and_say_why(env):
    a = env.client(A)
    a.api("MakeCollection", "ss", ("notes", ""))
    cases = [
        (("Query", "ssua{sv}", ("missing", "x", 5, {})), "UnknownCollection"),
        (("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("a", "x" * 100001)], {})), "TextTooLarge"),
        (("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("a", " ")], {})), "InvalidArgument"),
        (("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("a", "x")], {"schedule": ("s", "never")})), "InvalidArgument"),
        (("Query", "ssua{sv}", ("notes", "x", 500, {})), "InvalidArgument"),
        (("MakeCollection", "ss", ("bad name", "")), "InvalidArgument"),
    ]
    for (m, sig, body), name in cases:
        with pytest.raises(BusError) as ei:
            a.api(m, sig, body)
        assert ei.value.name == ERR + name, (m, ei.value)
    with pytest.raises(BusError) as ei:
        a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("a", "secret words")], {"schedule": ("s", "never")}))
    assert "secret" not in str(ei.value)
    a.admin  # noqa: B018
    with pytest.raises(BusError) as ei:
        a.api("Nonexistent")
    assert ei.value.name == "org.freedesktop.DBus.Error.UnknownMethod"
    with pytest.raises(BusError) as ei:
        a.api("Query", "s", ("x",))
    assert ei.value.name == "org.freedesktop.DBus.Error.InvalidArgs"
    e = env.engine
    e.set_quota(A, 1, 0)
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("a", "x")], {}))
    with pytest.raises(BusError) as ei:
        a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("b", "x")], {}))
    assert ei.value.name == ERR + "OverQuota"


# ---------------------------------------------------------------- identity and privacy over the bus
def test_the_system_decides_who_calls_and_collections_stay_private(env):
    a, b = env.client(A), env.client(B)
    a.api("MakeCollection", "ss", ("notes", ""))
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("g1", "the garden")], {}))
    wait_read(a, "notes", 1)
    # B cannot see, query, count or learn of it, whatever it says about itself
    assert b.api("ListCollections")[0] == []
    for member, sig, body in (("Query", "ssua{sv}", (f"{A}:notes", "garden", 5, {})), ("IndexState", "s", (f"{A}:notes",)),
                              ("Submit", "sa(sssa{sv})a{sv}", (f"{A}:notes", [D("x", "y")], {})),
                              ("Share", "ss", (f"{A}:notes", B)), ("RemoveCollection", "s", (f"{A}:notes",))):
        with pytest.raises(BusError) as ei:
            b.api(member, sig, body)
        assert ei.value.name == ERR + "UnknownCollection"
    # an owner-name argument is not an identity: B asking for "its" notes gets its own (empty) one
    b.api("MakeCollection", "ss", ("notes", ""))
    assert b.api("Query", "ssua{sv}", ("notes", "garden", 5, {}))[0] == []
    # sharing: read only; withdrawing is at once
    a.api("Share", "ss", ("notes", B))
    assert b.api("ListShared")[0] == [f"{A}:notes"]
    assert [r[0] for r in b.api("Query", "ssua{sv}", (f"{A}:notes", "garden", 5, {}))[0]] == ["g1"]
    with pytest.raises(BusError) as ei:
        b.api("Submit", "sa(sssa{sv})a{sv}", (f"{A}:notes", [D("x", "y")], {}))
    assert ei.value.name == ERR + "NotYours"
    a.api("Unshare", "ss", ("notes", B))
    with pytest.raises(BusError) as ei:
        b.api("Query", "ssua{sv}", (f"{A}:notes", "garden", 5, {}))
    assert ei.value.name == ERR + "UnknownCollection"
    # a process the system cannot place as an app is no app at this interface
    stranger = env.client(None)
    with pytest.raises(BusError) as ei:
        stranger.api("ListCollections")
    assert ei.value.name == ERR + "UnknownCaller"


def test_only_the_settings_app_administers_and_nobody_queries_across_apps(env):
    a, settings, b, stranger = env.client(A), env.client(SETTINGS), env.client(B), env.client(None)
    a.api("MakeCollection", "ss", ("notes", ""))
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("g1", "the garden", day="2026-01-01")], {}))
    wait_read(a, "notes", 1)
    a.api("Share", "ss", ("notes", B))
    rows = settings.admin("ListCollections")[0]
    assert [(r[0], r[1], r[2], r[5]) for r in rows] == [(A, "notes", 1, [B])] and rows[0][3] > 0
    # no query in the admin interface, for anyone
    with pytest.raises(BusError) as ei:
        settings.admin("Query", "sssua{sv}", (A, "notes", "garden", 5, {}))
    assert ei.value.name == "org.freedesktop.DBus.Error.UnknownMethod"
    for c in (a, b, stranger):
        for member, sig, body in (("ListCollections", "", ()), ("GetQuota", "s", (A,)), ("ModelsInUse", "", ()),
                                  ("DeleteCollection", "ss", (A, "notes")), ("SetQuota", "sxx", (A, 5, 0)),
                                  ("AppRemoved", "sb", (A, False))):
            with pytest.raises(BusError) as ei:
                c.admin(member, sig, body)
            assert ei.value.name == ERR + "NotAllowed"
    # settings does not become an app either
    with pytest.raises(BusError) as ei:
        settings.api("Query", "ssua{sv}", (f"{A}:notes", "garden", 5, {}))
    assert ei.value.name == ERR + "UnknownCollection"
    settings.admin("SetQuota", "sxx", (A, 2, 0))
    q = settings.admin("GetQuota", "s", (A,))[0]
    assert q["documents"] == ("x", 2) and q["documents_used"] == ("x", 1)
    assert settings.admin("ModelsInUse")[0] == ["standin-1"]
    assert settings.admin("AppRemoved", "sb", (A, True))[0] == 1
    assert settings.admin("ListCollections")[0][0][4] is True  # kept, unreadable
    settings.admin("DeleteCollection", "ss", (A, "notes"))
    assert settings.admin("ListCollections")[0] == []


# ---------------------------------------------------------------- the service asks owners (FR-022)
def test_the_owner_is_asked_to_resubmit_after_a_model_upgrade(env):
    a = env.client(A)
    owner = open_dbus_connection(bus=env.address)  # the app's own bus name, as an activatable app has
    r = owner.send_and_get_reply(new_method_call(DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                                                             interface="org.freedesktop.DBus"), "RequestName", "su", (A, 0)))
    assert r.body[0] == 1
    env.resolver.apps[owner.unique_name] = A  # the system knows this process is the app
    a.api("MakeCollection", "ss", ("notes", ""))
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("g1", "the garden"), D("t1", "a train")], {}))
    wait_read(a, "notes", 2)
    env.models.register(StandIn("standin-2", flip=True), 2)  # a system update installs a new model
    msg = owner.receive(timeout=10)
    assert (msg.header.fields[HeaderFields.member], msg.header.fields[HeaderFields.interface]) == (
        "ResubmitRequested", "org.glassine.Search1.Client")
    assert msg.header.fields[HeaderFields.path] == "/org/example/Alpha" and msg.body == ("notes", "model")
    (st,) = a.api("IndexState", "s", ("notes",))
    assert st["rereading"] == ("b", True) and st["model"] == ("s", "standin-1")
    assert [r[0] for r in a.api("Query", "ssua{sv}", ("notes", "garden", 5, {}))[0]][0] == "g1"
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("g1", "the garden"), D("t1", "a train")], {"reread": ("b", True)}))
    end = time.time() + 10
    while time.time() < end and a.api("IndexState", "s", ("notes",))[0]["reread_read"][1] < 2:
        time.sleep(0.05)
    assert a.api("FinishReread", "s", ("notes",))[0]["model"] == ("s", "standin-2")
    assert a.api("IndexState", "s", ("notes",))[0]["model"] == ("s", "standin-2")
    owner.close()


def test_a_process_squatting_on_an_apps_name_is_not_asked(env):
    a = env.client(A)
    squatter = open_dbus_connection(bus=env.address)
    squatter.send_and_get_reply(new_method_call(DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                                                            interface="org.freedesktop.DBus"), "RequestName", "su", (A, 0)))
    env.resolver.apps[squatter.unique_name] = B  # the system says it is another app
    a.api("MakeCollection", "ss", ("notes", ""))
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("g1", "the garden")], {}))
    wait_read(a, "notes", 1)
    env.models.register(StandIn("standin-2", flip=True), 2)
    end = time.time() + 5
    while time.time() < end and not env.engine._notified:
        time.sleep(0.05)
    assert env.engine._notified, "the service should have tried"
    time.sleep(0.3)
    with pytest.raises(TimeoutError):
        squatter.receive(timeout=0.5)
    squatter.close()


def test_a_query_is_not_queued_behind_indexing(env):
    class Slow(StandIn):
        def embed(self, texts, kind):
            if kind == "document":
                time.sleep(0.05 * len(texts))
            return super().embed(texts, kind)
    slow = Slow("standin-1")
    env.models.register(slow, 1)
    a = env.client(A)
    a.api("MakeCollection", "ss", ("notes", ""))
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D("seed", "the garden")], {}))
    wait_read(a, "notes", 1)
    a.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D(f"d{i}", "a train") for i in range(100)], {}))
    t0 = time.time()
    for _ in range(5):
        a.api("Query", "ssua{sv}", ("notes", "garden", 3, {}))
    elapsed = time.time() - t0
    assert a.api("IndexState", "s", ("notes",))[0]["waiting"][1] > 0, "indexing should still be running"
    assert elapsed < 1.5


# ---------------------------------------------------------------- the command-line tool (FR-033)
def test_the_command_line_tool_has_an_app_identity_and_sees_only_its_own(env, monkeypatch, capsys):
    a, b = env.client(A), env.client(B)
    for c, doc_id in ((a, "g1"), (b, "b1")):
        c.api("MakeCollection", "ss", ("notes", ""))
        c.api("Submit", "sa(sssa{sv})a{sv}", ("notes", [D(doc_id, "the garden", day="2026-01-05")], {}))
        wait_read(c, "notes", 1)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", env.address)
    # the tool's own connection is identified like any app's: here as the app A
    real_open = cli.open_dbus_connection
    who = {"app": A}

    def opened(bus):
        conn = real_open(bus=bus)
        env.resolver.apps.pop(conn.unique_name, None)
        if who["app"]:
            env.resolver.apps[conn.unique_name] = who["app"]
        return conn
    monkeypatch.setattr(cli, "open_dbus_connection", lambda bus: opened(bus))
    assert cli.main(["--json", "list"]) == 0
    assert [r["collection"] for r in json.loads(capsys.readouterr().out)] == ["notes"]  # not B's
    assert cli.main(["--json", "query", "notes", "Garten", "-n", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in out["results"]] == ["g1"] and out["state"]["read"] == 1
    assert cli.main(["--json", "query", "notes", "garden", "-w", "day>=2026-02-01"]) == 0
    assert json.loads(capsys.readouterr().out)["results"] == []
    assert cli.main(["--json", "state", "notes"]) == 0
    assert json.loads(capsys.readouterr().out)["waiting"] == 0
    # another app's collection is not there for it: not listed, not queried, not counted
    for argv in (["query", f"{B}:notes", "garden"], ["state", f"{B}:notes"]):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert "UnknownCollection" in str(ei.value)
    b.api("Share", "ss", ("notes", A))  # shared with it: listed and readable
    assert cli.main(["--json", "list"]) == 0
    assert [r["collection"] for r in json.loads(capsys.readouterr().out)] == ["notes", f"{B}:notes"]
    assert cli.main(["--json", "query", f"{B}:notes", "garden"]) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["results"]] == ["b1"]
    # a process the system cannot place gets a plain refusal, whoever it is
    who["app"] = None
    for argv in (["list"], ["query", "notes", "garden"], ["state", f"{A}:notes"]):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert "UnknownCaller" in str(ei.value)


def test_no_service_is_a_plain_unavailable(bus_address, monkeypatch, capsys):
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", bus_address)
    assert cli.main(["list"]) == 3
    assert "unavailable" in capsys.readouterr().err
    c = open_dbus_connection(bus=bus_address)
    r = c.send_and_get_reply(new_method_call(DBusAddress(OBJECT_PATH, bus_name=BUS_NAME, interface=IFACE), "ListCollections"), timeout=10)
    assert r.header.message_type == MessageType.error
    assert r.header.fields[HeaderFields.error_name] in ("org.freedesktop.DBus.Error.ServiceUnknown", "org.freedesktop.DBus.Error.NameHasNoOwner")
    c.close()
