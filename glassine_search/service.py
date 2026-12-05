# SPDX-License-Identifier: GPL-2.0-or-later
"""The session-bus service: org.glassine.Search1 (FR-030).

A thin layer: it identifies the caller from the bus daemon's credentials (never from an
argument, FR-032), turns D-Bus values into plain ones, calls the engine, and turns failures
into named errors (FR-031). Indexing, the re-read check and maintenance run on one worker
thread beside the bus loop, so a query is never queued behind indexing (FR-007).
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
from pathlib import Path

from jeepney import (DBusAddress, HeaderFields, MessageFlag, MessageType, new_error, new_method_call,
                     new_method_return)
from jeepney.io.blocking import open_dbus_connection

from . import ADMIN_IFACE, BUS_NAME, CLIENT_IFACE, IFACE, INTERFACE_VERSION, OBJECT_PATH
from .engine import Engine
from .errors import ERROR_PREFIX, InvalidArgument, NotAllowed, SearchError, UnknownCaller
from .identity import ProcResolver, Resolver
from .limits import LIMITS
from .model import ModelStore
from .power import SystemPower

XML_PATH = Path(__file__).with_name("org.glassine.Search1.xml")
DEFAULT_ADMIN_APPS = ("org.glassine.Settings",)


# ---------------------------------------------------------------- D-Bus values <-> plain values
def unwrap(v):
    """A variant (signature, value) -> plain value; a{sv} -> dict."""
    sig, val = v
    if sig == "a{sv}":
        return {k: unwrap(x) for k, x in val.items()}
    return val


def wrap(v):
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, int):
        return ("x", v)
    if isinstance(v, float):
        return ("d", v)
    if isinstance(v, str):
        return ("s", v)
    if isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
        return ("as", list(v))
    if isinstance(v, dict):
        return ("a{sv}", {k: wrap(x) for k, x in v.items()})
    raise TypeError(type(v))


def wrap_dict(d: dict) -> dict:
    return {k: wrap(v) for k, v in d.items()}


def unwrap_filter(flt: dict) -> dict:
    out = {}
    for k, v in flt.items():
        out[k] = unwrap(v)
    return out


def _doc(t) -> dict:
    id_, text, lang, meta = t
    return {"id": id_, "text": text, "lang": lang, "meta": {k: unwrap(v) for k, v in meta.items()}}


class Caller:
    def __init__(self, app: str | None, uid: int):
        self.app, self.uid = app, uid


class Service:
    def __init__(self, engine: Engine, *, bus: str | None = None, resolver: Resolver | None = None,
                 admin_apps=DEFAULT_ADMIN_APPS, person_access: bool = True, idle_exit_s: float = 300.0,
                 poll_s: float = 5.0, recheck_models_s: float = 300.0, uid: int | None = None):
        self.engine = engine
        self.bus = bus or "SESSION"
        self.resolver = resolver or ProcResolver()
        self.admin_apps = set(admin_apps)
        self.person_access = person_access
        self.idle_exit_s = idle_exit_s
        self.poll_s = poll_s
        self.recheck_models_s = recheck_models_s
        self.uid = os.getuid() if uid is None else uid
        self._creds: dict[str, Caller] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._aux_lock = threading.RLock()
        self._last_activity = time.monotonic()
        self.srv = None
        self.aux = None
        self.thread: threading.Thread | None = None
        self.engine.notify = self._notify_owner
        self.xml = XML_PATH.read_text(encoding="utf-8")
        self.methods = self._method_table()

    # ---------------------------------------------------------------- method tables
    def _method_table(self):
        e = self.engine
        U = lambda f: f  # noqa: E731
        main = {
            "MakeCollection": ("ss", "", lambda c, n, loc: e.make_collection(self._app(c), n, loc)),
            "RemoveCollection": ("s", "", lambda c, n: e.remove_collection(self._app(c), n)),
            "ListCollections": ("", "as", lambda c: (e.list_collections(self._app(c)),)),
            "ListShared": ("", "as", lambda c: (e.list_shared(self._app(c)),)),
            "Submit": ("sa(sssa{sv})a{sv}", "a{sv}", self._submit),
            "RemoveDocuments": ("sas", "x", lambda c, n, ids: (e.remove_documents(self._app(c), n, ids),)),
            "Query": ("ssua{sv}", "a(sda{sv})a{sv}", self._query),
            "IndexState": ("s", "a{sv}", lambda c, n: (wrap_dict(e.index_state(self._app(c), n)),)),
            "Share": ("ss", "", lambda c, n, a: e.share(self._app(c), n, a)),
            "Unshare": ("ss", "", lambda c, n, a: e.unshare(self._app(c), n, a)),
            "Shares": ("s", "as", lambda c, n: (e.shares(self._app(c), n),)),
            "SetSchedule": ("ssb", "", lambda c, n, s, o: e.set_schedule(self._app(c), n, s, o)),
            "FinishReread": ("s", "a{sv}", lambda c, n: (wrap_dict(e.finish_reread(self._app(c), n)),)),
            "GetLimits": ("", "a{sv}", lambda c: (wrap_dict(dict(LIMITS, interface_version=INTERFACE_VERSION)),)),
            "GetModel": ("", "a{sv}", lambda c: (wrap_dict(e.models.describe()),)),
        }
        admin = {
            "ListCollections": ("", "a(ssxxbasa{sv})", self._admin_list),
            "IndexState": ("ss", "a{sv}", lambda c, a, n: (wrap_dict(self._read(c) or e.admin_state(a, n)),)),
            "Query": ("sssua{sv}", "a(sda{sv})a{sv}", self._admin_query),
            "GetQuota": ("s", "a{sv}", self._admin_get_quota),
            "ModelsInUse": ("", "as", lambda c: (self._read(c) or e.models_in_use(),)),
            "DeleteCollection": ("ss", "", lambda c, a, n: (self._admin(c), e.admin_delete(a, n))[1]),
            "SetQuota": ("sxx", "", lambda c, a, d, b: (self._admin(c), e.set_quota(a, d, b))[1]),
            "AppRemoved": ("sb", "x", lambda c, a, k: (self._admin(c), (e.app_removed(a, k),))[1]),
        }
        return {IFACE: main, ADMIN_IFACE: admin}

    # ---------------------------------------------------------------- caller checks
    def _app(self, c: Caller) -> str:
        if c.app is None:
            raise UnknownCaller("the service does not know this caller as an app at interface version "
                                f"{INTERFACE_VERSION}")
        return c.app

    def _admin(self, c: Caller) -> None:
        if c.app not in self.admin_apps:
            raise NotAllowed("only the system's settings may do that")

    def _read(self, c: Caller):
        """Read-only admin rights: the settings app, or the person's own process (FR-033)."""
        if c.app in self.admin_apps or (c.app is None and self.person_access):
            return None
        raise NotAllowed("this caller may not look at other apps' collections")

    def _person(self, c: Caller) -> None:
        if not (c.app is None and self.person_access):
            raise NotAllowed("only the person's own command-line tool may query across apps")

    # ---------------------------------------------------------------- handlers needing shapes
    def _submit(self, c, name, docs, options):
        opts = unwrap_filter(options)
        r = self.engine.submit(self._app(c), name, [_doc(d) for d in docs],
                               schedule=opts.get("schedule", ""), reread=bool(opts.get("reread", False)))
        self._wake.set()
        return (wrap_dict(r),)

    @staticmethod
    def _results(res, state):
        return ([(i, s, wrap_dict(m)) for i, s, m in res], wrap_dict(state))

    def _query(self, c, name, text, limit, flt):
        res, state = self.engine.query(self._app(c), name, text, limit, unwrap_filter(flt))
        return self._results(res, state)

    def _admin_list(self, c):
        self._read(c)
        return ([(d["app"], d["name"], d["documents"], d["bytes"], d["kept"], d["shared_with"],
                  wrap_dict(d["state"])) for d in self.engine.list_all()],)

    def _admin_query(self, c, app, name, text, limit, flt):
        self._person(c)
        res, state = self.engine.admin_query(app, name, text, limit, unwrap_filter(flt))
        return self._results(res, state)

    def _admin_get_quota(self, c, app):
        self._read(c)
        docs, bytes_ = self.engine.quota(app)
        with self.engine.lock:
            ud, ub = self.engine._usage(app)
        return (wrap_dict({"documents": docs, "index_bytes": bytes_, "documents_used": ud,
                           "index_bytes_used": ub}),)

    # ---------------------------------------------------------------- identity
    def identify(self, sender: str) -> Caller:
        c = self._creds.get(sender)
        if c is not None:
            return c
        from jeepney.bus_messages import message_bus
        with self._aux_lock:
            reply = self.aux.send_and_get_reply(
                new_method_call(message_bus, "GetConnectionCredentials", "s", (sender,)), timeout=5.0)
        if reply.header.message_type == MessageType.error:
            raise UnknownCaller("the bus does not know this caller")
        creds = reply.body[0]
        uid = creds.get("UnixUserID", (None, -1))[1]
        pid = creds.get("ProcessID", (None, 0))[1]
        if uid != self.uid:
            raise UnknownCaller("callers of another user are not served")
        app = self.resolver.resolve(sender, uid, pid)
        c = Caller(app, uid)
        if len(self._creds) > 1024:
            self._creds.clear()
        self._creds[sender] = c
        return c

    # ---------------------------------------------------------------- calls to apps
    def _notify_owner(self, app: str, name: str, reason: str) -> None:
        """Ask an app to resubmit a collection (FR-022): a call to the app's own bus name, which the
        bus starts if the app is activatable. No reply is awaited; an unreachable owner keeps
        working with the old model."""
        if self.aux is None:
            return
        from jeepney.bus_messages import message_bus
        with self._aux_lock:
            r = self.aux.send_and_get_reply(new_method_call(message_bus, "GetNameOwner", "s", (app,)), timeout=5.0)
        if r.header.message_type == MessageType.method_return:
            try:
                if self.identify(r.body[0]).app != app:
                    return  # somebody else sits on the app's name: nothing is sent to it
            except SearchError:
                return
        # no owner: the app is not running; the bus starts it if it is activatable
        path = "/" + app.replace(".", "/").replace("-", "_")
        msg = new_method_call(DBusAddress(path, bus_name=app, interface=CLIENT_IFACE),
                              "ResubmitRequested", "ss", (name, reason))
        msg.header.flags |= MessageFlag.no_reply_expected
        with self._aux_lock:
            self.aux.send(msg)

    # ---------------------------------------------------------------- bus loop
    def connect(self) -> None:
        self.srv = open_dbus_connection(bus=self.bus)
        self.aux = open_dbus_connection(bus=self.bus)
        from jeepney.bus_messages import message_bus
        r = self.srv.send_and_get_reply(new_method_call(message_bus, "RequestName", "su", (BUS_NAME, 0)), timeout=5.0)
        if r.header.message_type == MessageType.error or r.body[0] not in (1, 4):
            raise RuntimeError(f"cannot own {BUS_NAME} on the session bus (already running?)")

    def handle(self, msg) -> None:
        h = msg.header
        if h.message_type != MessageType.method_call:
            return
        f = h.fields
        sender = f.get(HeaderFields.sender)
        iface = f.get(HeaderFields.interface)
        member = f.get(HeaderFields.member)
        path = f.get(HeaderFields.path)
        self._last_activity = time.monotonic()
        try:
            if iface == "org.freedesktop.DBus.Peer":
                return self._reply(msg, "", ())
            if iface == "org.freedesktop.DBus.Introspectable" and member == "Introspect":
                return self._reply(msg, "s", (self.xml,))
            if path != OBJECT_PATH or iface not in self.methods or member not in self.methods[iface]:
                return self._error(msg, "org.freedesktop.DBus.Error.UnknownMethod", f"no method {member}")
            in_sig, out_sig, fn = self.methods[iface][member]
            if h.fields.get(HeaderFields.signature, "") != in_sig:
                return self._error(msg, "org.freedesktop.DBus.Error.InvalidArgs", f"{member} takes ({in_sig})")
            caller = self.identify(sender)
            out = fn(caller, *msg.body)
            self._reply(msg, out_sig, out if isinstance(out, tuple) else (() if out is None else (out,)))
        except SearchError as e:
            self._error(msg, e.dbus_name, str(e))
        except Exception as e:  # never put what the caller sent into an error
            print(f"glassine-search: internal error in {member}: {type(e).__name__}", file=sys.stderr)
            self._error(msg, ERROR_PREFIX + "Failed", "internal error")

    def _reply(self, msg, sig, body) -> None:
        if msg.header.flags & MessageFlag.no_reply_expected:
            return
        self.srv.send(new_method_return(msg, sig, body))

    def _error(self, msg, name, text) -> None:
        if msg.header.flags & MessageFlag.no_reply_expected:
            return
        self.srv.send(new_error(msg, name, "s", (text,)))

    # ---------------------------------------------------------------- worker
    def _worker(self) -> None:
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)  # yield to the person
        except (OSError, AttributeError):
            pass
        last_check = -1e9
        try:
            for app, name, _ in self.engine.lost_pending():
                self._notify_owner(app, name, "restart")
        except Exception:
            pass
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                if now - last_check >= self.recheck_models_s:
                    last_check = now
                    self.engine.check_models()
                while not self._stop.is_set() and self.engine.index_step() > 0:
                    time.sleep(0.05)  # a breath between small batches
                self.engine.release_idle()
                if self.engine.maintenance_due():
                    self.engine.maintenance()
            except Exception as e:
                print(f"glassine-search: worker: {type(e).__name__}", file=sys.stderr)
            self._wake.wait(self.poll_s)
            self._wake.clear()

    def start(self) -> None:
        self.connect()
        self.thread = threading.Thread(target=self._worker, name="indexer", daemon=True)
        self.thread.start()

    def serve(self) -> None:
        """The bus loop. Returns when asked to stop or after the idle time with nothing waiting."""
        while not self._stop.is_set():
            try:
                msg = self.srv.receive(timeout=1.0)
            except TimeoutError:
                if (time.monotonic() - self._last_activity > self.idle_exit_s and self.engine.can_exit()):
                    break
                continue
            except (OSError, ConnectionError):
                break
            self.handle(msg)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self.thread:
            self.thread.join(timeout=10)
        for c in (self.srv, self.aux):
            try:
                if c:
                    c.close()
            except OSError:
                pass


def default_root() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(base) / "glassine" / "search"


def default_data_folder(app: str):
    """An app's own data folder as the host sees it: Flatpak's, else the XDG one by app id."""
    var = Path(os.path.expanduser("~/.var/app")) / app
    if var.is_dir():
        return var
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    p = Path(base) / app
    return p if p.is_dir() else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="glassine-search-service", description="System semantic search service")
    ap.add_argument("--models", type=Path, help="models directory (default $GLASSINE_SEARCH_MODELS or /usr/share/glassine/search/models)")
    ap.add_argument("--root", type=Path, help="where collections live (default ~/.local/share/glassine/search)")
    ap.add_argument("--bus", help="bus address (default: the session bus)")
    ap.add_argument("--idle-exit", type=float, default=300.0, help="seconds without calls before exiting (0: never)")
    ap.add_argument("--admin-app", action="append", help="app id allowed to administer (default org.glassine.Settings)")
    ap.add_argument("--no-person", action="store_true", help="refuse the command-line tool (callers outside any app)")
    a = ap.parse_args(argv)
    models = ModelStore(a.models)
    engine = Engine(a.root or default_root(), models, power=SystemPower(), data_folder=default_data_folder)
    svc = Service(engine, bus=a.bus, admin_apps=a.admin_app or DEFAULT_ADMIN_APPS, person_access=not a.no_person,
                  idle_exit_s=a.idle_exit or 1e12)
    signal.signal(signal.SIGTERM, lambda *_: svc._stop.set())
    signal.signal(signal.SIGINT, lambda *_: svc._stop.set())
    svc.start()
    try:
        svc.serve()
    finally:
        svc.stop()
        try:
            engine.maintenance(only_dirty=True)
        finally:
            engine.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
