# SPDX-License-Identifier: GPL-2.0-or-later
"""glassine-search: the command-line tool for the caller's own collections (FR-033).

It talks to the service over the session bus by the same rules as an app: the system
identifies it, and it sees only the collections its identity owns or that were shared with
it. A process the system cannot place as an app is refused. Read only: list, query, state.

Its own identity is the app id org.glassine.SearchCli: where the system has a launch helper
(``glassine-app-run``, GlassineOS/docs decision 0019), the tool starts itself again through
it, as that app, wherever it was started from. So it reaches the collections that id owns or
was given, never those of the app or terminal it was started in. Without the helper it runs
as whatever the system says it is.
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


APP_ID = "org.glassine.SearchCli"
APP_RUN = "glassine-app-run"
APP_RUN_TRIED = "GLASSINE_SEARCH_CLI_AS_APP"  # set for the second start: never a third


def start_as_app(args: list[str], proc: Path = Path("/proc")) -> None:
    """Runs the tool again as its own app, through the system's launch helper.

    Returns when there is nothing to do: already that app, no helper, or tried once.
    """
    if os.environ.get(APP_RUN_TRIED):
        return
    try:
        if app_id_from_cgroup((proc / "self" / "cgroup").read_text()) == APP_ID:
            return
    except OSError:
        pass
    helper = shutil.which(APP_RUN)
    if not helper:
        return
    os.environ[APP_RUN_TRIED] = "1"
    try:
        os.execv(helper, [helper, APP_ID, sys.executable, "-m", "glassine_search.cli", *args])
    except OSError:
        return


def main(argv=None) -> int:
    if argv is None:  # the installed command (tests and callers with their own argv run in place)
        start_as_app(sys.argv[1:])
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
