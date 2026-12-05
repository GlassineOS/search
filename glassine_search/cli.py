# SPDX-License-Identifier: GPL-2.0-or-later
"""glassine-search: the command-line tool for the caller's own collections (FR-033).

It talks to the service over the session bus by the same rules as an app: the system
identifies it, and it sees only the collections its identity owns or that were shared with
it. A process the system cannot place as an app is refused. Read only: list, query, state.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from jeepney import DBusAddress, MessageType, new_method_call
from jeepney.io.blocking import open_dbus_connection

from . import BUS_NAME, IFACE, OBJECT_PATH
from .errors import ERROR_PREFIX
from .identity import app_id_from_cgroup

CLI_APP_ID = "org.glassine.SearchCli"
_SCOPE_MARK = "GLASSINE_SEARCH_CLI_SCOPED"

ADDR = DBusAddress(OBJECT_PATH, bus_name=BUS_NAME, interface=IFACE)


class Unavailable(Exception):
    pass


def plain(v):
    sig, val = v
    return {k: plain(x) for k, x in val.items()} if sig == "a{sv}" else val


def parse_value(s: str):
    if s in ("true", "false"):
        return ("b", s == "true")
    try:
        return ("x", int(s))
    except ValueError:
        pass
    try:
        return ("d", float(s))
    except ValueError:
        return ("s", s)


def parse_filters(items: list[str]) -> dict:
    """FIELD=VALUE, FIELD>=VALUE, FIELD<=VALUE, FIELD>VALUE, FIELD<VALUE."""
    out: dict = {}
    for it in items or []:
        for op, key in ((">=", "gte"), ("<=", "lte"), (">", "gt"), ("<", "lt"), ("=", None)):
            if op in it:
                f, v = it.split(op, 1)
                if key is None:
                    out[f] = parse_value(v)
                else:
                    cur = out.setdefault(f, ("a{sv}", {}))
                    cur[1][key] = parse_value(v)
                break
        else:
            raise SystemExit(f"bad filter {it!r}: use FIELD=VALUE, FIELD>=VALUE, FIELD<=VALUE")
    return out


def call(conn, member, sig="", body=()):
    reply = conn.send_and_get_reply(new_method_call(ADDR, member, sig, body), timeout=30.0)
    if reply.header.message_type == MessageType.error:
        from jeepney import HeaderFields
        name = reply.header.fields.get(HeaderFields.error_name, "")
        text = reply.body[0] if reply.body else ""
        if name.startswith("org.freedesktop.DBus.Error.") and name.split(".")[-1] in (
                "ServiceUnknown", "NoReply", "NameHasNoOwner", "Spawn"):
            raise Unavailable("the search service is not available")
        raise SystemExit(f"{name.removeprefix(ERROR_PREFIX)}: {text}")
    return reply.body


def in_cli_scope(cgroup: Path = Path("/proc/self/cgroup")) -> bool:
    try:
        return app_id_from_cgroup(cgroup.read_text()) == CLI_APP_ID
    except OSError:
        return False


def ensure_identity(argv, cgroup: Path = Path("/proc/self/cgroup"), execve=os.execve, which=shutil.which,
                    environ=os.environ) -> int | None:
    """Make sure this process runs in the CLI's own app scope (FR-032/FR-033).

    Not in the scope: re-exec under ``systemd-run --user --scope`` with the unit name the
    resolver maps to CLI_APP_ID. Returns an exit code when that is impossible (never goes on
    unidentified); returns None when the process is in the scope and may continue.
    """
    if in_cli_scope(cgroup):
        return None
    if environ.get(_SCOPE_MARK):
        print("unavailable: the command did not end up in its systemd scope", file=sys.stderr)
        return 3
    run = which("systemd-run")
    if not run:
        print("unavailable: systemd-run not found; the command needs a systemd user session "
              "to be identified", file=sys.stderr)
        return 3
    unit = f"app-glassine-{CLI_APP_ID}-{os.getpid()}.scope"
    env = dict(environ)
    env[_SCOPE_MARK] = "1"
    cmd = [run, "--user", "--scope", "--quiet", f"--unit={unit}", "--",
           sys.executable, "-m", "glassine_search.cli", *argv]
    try:
        execve(run, cmd, env)
    except OSError as e:
        print(f"unavailable: cannot start systemd-run ({e.strerror})", file=sys.stderr)
        return 3
    return 3  # pragma: no cover


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="glassine-search", description=__doc__)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="your collections and those shared with you")
    q = sub.add_parser("query", help="ask a collection by meaning")
    q.add_argument("collection", help="NAME, or OWNER-APP-ID:NAME for one shared with you")
    q.add_argument("text")
    q.add_argument("-n", "--limit", type=int, default=10)
    q.add_argument("-w", "--where", action="append", help="FIELD=VALUE, FIELD>=VALUE, ... (repeatable)")
    s = sub.add_parser("state", help="how much of a collection is read")
    s.add_argument("collection", help="NAME, or OWNER-APP-ID:NAME for one shared with you")
    a = ap.parse_args(argv)
    rc = ensure_identity(sys.argv[1:] if argv is None else list(argv))
    if rc is not None:
        return rc
    try:
        conn = open_dbus_connection(bus="SESSION")
    except Exception as e:
        print(f"unavailable: no session bus ({type(e).__name__})", file=sys.stderr)
        return 3
    try:
        if a.cmd == "list":
            (own,) = call(conn, "ListCollections")
            (shared,) = call(conn, "ListShared")
            out = []
            for ref in own + shared:
                (st,) = call(conn, "IndexState", "s", (ref,))
                out.append(dict(collection=ref, own=ref in own, state=plain(("a{sv}", st))))
            if a.json:
                print(json.dumps(out, indent=1))
            else:
                for r in out:
                    st = r["state"]
                    print(f"{r['collection']}  {st['read']} read, {st['waiting']} waiting"
                          + ("" if r["own"] else "  [shared with you]"))
        elif a.cmd == "state":
            (st,) = call(conn, "IndexState", "s", (a.collection,))
            st = plain(("a{sv}", st))
            if a.json:
                print(json.dumps(st, indent=1))
            else:
                for k, v in st.items():
                    print(f"{k}: {v}")
        elif a.cmd == "query":
            res, st = call(conn, "Query", "ssua{sv}", (a.collection, a.text, a.limit, parse_filters(a.where)))
            st = plain(("a{sv}", st))
            rows = [dict(id=r[0], score=round(r[1], 4), metadata=plain(("a{sv}", r[2]))) for r in res]
            if a.json:
                print(json.dumps({"results": rows, "state": st}, indent=1))
            else:
                for r in rows:
                    print(f"{r['score']:.3f}  {r['id']}  {json.dumps(r['metadata'], ensure_ascii=False)}")
                print(f"# {st['read']} read, {st['waiting']} waiting, model {st['model'] or '-'}", file=sys.stderr)
    except Unavailable as e:
        print(f"unavailable: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
