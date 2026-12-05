# SPDX-License-Identifier: GPL-2.0-or-later
"""glassine-search: the person's command-line tool for their own collections (FR-033).

Run as the person; talks to the service over the session bus like any app and sees only
what the person's session owns. Read only: list, query, state.
"""
from __future__ import annotations

import argparse
import json
import sys

from jeepney import DBusAddress, MessageType, new_method_call
from jeepney.io.blocking import open_dbus_connection

from . import ADMIN_IFACE, BUS_NAME, OBJECT_PATH
from .errors import ERROR_PREFIX

ADDR = DBusAddress(OBJECT_PATH, bus_name=BUS_NAME, interface=ADMIN_IFACE)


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


def split_ref(ref: str) -> tuple[str, str]:
    if ":" not in ref:
        raise SystemExit("name a collection as APP:NAME (see `glassine-search list`)")
    a, n = ref.split(":", 1)
    return a, n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="glassine-search", description=__doc__)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="the person's collections: app, name, documents, size")
    q = sub.add_parser("query", help="ask a collection by meaning")
    q.add_argument("collection", help="APP:NAME")
    q.add_argument("text")
    q.add_argument("-n", "--limit", type=int, default=10)
    q.add_argument("-w", "--where", action="append", help="FIELD=VALUE, FIELD>=VALUE, ... (repeatable)")
    s = sub.add_parser("state", help="how much of a collection is read")
    s.add_argument("collection", help="APP:NAME")
    sub.add_parser("model", help="models the collections need")
    a = ap.parse_args(argv)
    try:
        conn = open_dbus_connection(bus="SESSION")
    except Exception as e:
        print(f"unavailable: no session bus ({type(e).__name__})", file=sys.stderr)
        return 3
    try:
        if a.cmd == "list":
            (rows,) = call(conn, "ListCollections")
            out = [dict(app=r[0], name=r[1], documents=r[2], bytes=r[3], kept=r[4], shared_with=r[5],
                        state=plain(("a{sv}", r[6]))) for r in rows]
            if a.json:
                print(json.dumps(out, indent=1))
            else:
                for r in out:
                    st = r["state"]
                    print(f"{r['app']}:{r['name']}  {r['documents']} documents ({st['read']} read, {st['waiting']} waiting)  "
                          f"{r['bytes'] / 1e6:.1f} MB" + ("  [kept, unreadable]" if r["kept"] else "")
                          + (f"  shared with {', '.join(r['shared_with'])}" if r["shared_with"] else ""))
        elif a.cmd == "state":
            app, name = split_ref(a.collection)
            (st,) = call(conn, "IndexState", "ss", (app, name))
            st = plain(("a{sv}", st))
            if a.json:
                print(json.dumps(st, indent=1))
            else:
                for k, v in st.items():
                    print(f"{k}: {v}")
        elif a.cmd == "query":
            app, name = split_ref(a.collection)
            res, st = call(conn, "Query", "sssua{sv}", (app, name, a.text, a.limit, parse_filters(a.where)))
            st = plain(("a{sv}", st))
            rows = [dict(id=r[0], score=round(r[1], 4), metadata=plain(("a{sv}", r[2]))) for r in res]
            if a.json:
                print(json.dumps({"results": rows, "state": st}, indent=1))
            else:
                for r in rows:
                    print(f"{r['score']:.3f}  {r['id']}  {json.dumps(r['metadata'], ensure_ascii=False)}")
                print(f"# {st['read']} read, {st['waiting']} waiting, model {st['model'] or '-'}", file=sys.stderr)
        elif a.cmd == "model":
            (m,) = call(conn, "ModelsInUse")
            print("\n".join(m))
    except Unavailable as e:
        print(f"unavailable: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
