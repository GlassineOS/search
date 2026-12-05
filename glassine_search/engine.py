# SPDX-License-Identifier: GPL-2.0-or-later
"""The service's core, without a bus: collections, access, quotas, queries, indexing, re-reads.

Everything the bus layer does goes through here with the caller's *app id* already resolved by
the system (FR-032); the engine never takes an identity from an argument of the caller.
The clock, the power state, the models and the place where an owner's data folder is are
injected, so the whole of it runs on a host with a fake clock and a stand-in model.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np

from . import schedule as sched
from .errors import (SearchError, InvalidArgument, ModelUnavailable, NotAllowed, NotYours, OverQuota,
                     ServiceStopped, StorageFull, TextTooLarge, UnknownCollection)
from .limits import APP_RE, FIELD_RE, LANG_RE, LIMITS, NAME_RE
from .model import ModelStore, normalize
from .schedule import PowerState
from .store import Store

KEPT = "kept"
TIE_DECIMALS = 6  # scores equal to this many decimals tie (then by document id)
PART_CAP = 256  # parts of one very long text (Edge cases)


@dataclass
class Pending:
    text: str
    lang: str
    meta: dict
    fp: str
    schedule: str  # "" = the collection's default
    kind: str  # "normal" | "reread"


def split_parts(text: str, max_chars: int) -> list[str]:
    """A text longer than max_chars is read in parts, cut at paragraph, line or word boundaries."""
    if len(text) <= max_chars:
        return [text]
    parts: list[str] = []
    rest = text
    while len(rest) > max_chars and len(parts) < PART_CAP - 1:
        cut = max(rest.rfind("\n\n", 0, max_chars), rest.rfind("\n", 0, max_chars),
                  rest.rfind(". ", 0, max_chars), rest.rfind(" ", 0, max_chars))
        if cut < max_chars // 2:
            cut = max_chars
        parts.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        parts.append(rest[:max_chars])
    return [p for p in parts if p]


def _is_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _cmp_ok(a, b) -> bool:
    return (_is_num(a) and _is_num(b)) or (isinstance(a, str) and isinstance(b, str))


def _matches(meta: dict, flt: dict) -> bool:
    for field, cond in flt.items():
        if field not in meta:
            return False
        v = meta[field]
        if not isinstance(cond, dict):
            if isinstance(cond, bool) != isinstance(v, bool) or (_is_num(cond) != _is_num(v)) \
                    or (isinstance(cond, str) != isinstance(v, str)):
                return False
            if v != cond:
                return False
            continue
        for op, bound in cond.items():
            if not _cmp_ok(v, bound):
                return False
            if op == "eq" and not v == bound:
                return False
            if op == "gte" and not v >= bound:
                return False
            if op == "lte" and not v <= bound:
                return False
            if op == "gt" and not v > bound:
                return False
            if op == "lt" and not v < bound:
                return False
    return True


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise InvalidArgument("a collection name is 1-64 characters of letters, digits, . _ -")
    return name


def validate_app(app: str) -> str:
    if not isinstance(app, str) or not APP_RE.match(app):
        raise InvalidArgument("not a valid app id")
    return app


def validate_meta(meta: dict) -> dict:
    if not isinstance(meta, dict):
        raise InvalidArgument("metadata must be a map")
    if len(meta) > LIMITS["max_metadata_fields"]:
        raise TextTooLarge(f"at most {LIMITS['max_metadata_fields']} metadata fields")
    out = {}
    for k, v in meta.items():
        if not isinstance(k, str) or not FIELD_RE.match(k) or len(k.encode()) > LIMITS["max_metadata_key_bytes"]:
            raise InvalidArgument("invalid metadata field name")
        if isinstance(v, bool) or _is_num(v):
            if isinstance(v, float) and v != v:
                raise InvalidArgument("metadata number is not a number")
            out[k] = v
        elif isinstance(v, str):
            if len(v.encode()) > LIMITS["max_metadata_string_bytes"]:
                raise TextTooLarge(f"a metadata string is at most {LIMITS['max_metadata_string_bytes']} bytes")
            out[k] = v
        else:
            raise InvalidArgument("metadata values are numbers, dates or short strings")
    return out


def validate_filter(flt: dict) -> dict:
    if not isinstance(flt, dict):
        raise InvalidArgument("the filter must be a map")
    if len(flt) > LIMITS["max_filter_fields"]:
        raise InvalidArgument("too many filter fields")
    for k, c in flt.items():
        if not isinstance(k, str) or not FIELD_RE.match(k):
            raise InvalidArgument("invalid filter field name")
        if isinstance(c, dict):
            for op, b in c.items():
                if op not in ("eq", "gte", "lte", "gt", "lt") or not (_is_num(b) or isinstance(b, str)):
                    raise InvalidArgument("a range is eq, gte, lte, gt or lt with a number or a string")
        elif not (isinstance(c, (bool, str)) or _is_num(c)):
            raise InvalidArgument("a filter value is a number, a string or a range")
    return flt


class Engine:
    def __init__(self, root: Path, models: ModelStore, *,
                 clock: Callable[[], datetime] = datetime.now,
                 power: Callable[[], PowerState] = lambda: PowerState(),
                 data_folder: Callable[[str], Path | None] = lambda app: None,
                 notify: Callable[[str, str, str], None] = lambda app, name, reason: None,
                 mono: Callable[[], float] = time.monotonic,
                 cache_idle_s: float = 60.0,
                 yield_after_query_s: float = 2.0):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.models = models
        self.clock = clock
        self.power = power
        self.data_folder = data_folder
        self.notify = notify
        self.mono = mono
        self.cache_idle_s = cache_idle_s
        self.yield_after_query_s = yield_after_query_s
        self.lock = threading.RLock()
        self._stopping = False
        self._stores: dict[tuple[str, str], Store] = {}
        self._queues: dict[tuple[str, str], OrderedDict[str, Pending]] = {}
        self._ver: dict[tuple[str, str], int] = {}
        self._cache: dict[tuple[str, str, str], tuple[int, tuple, float]] = {}
        self._notified: set[tuple[str, str, str]] = set()
        self._last_query = -1e9
        self.reg = sqlite3.connect(self.root / "registry.db", check_same_thread=False, isolation_level=None)
        self.reg.execute("PRAGMA secure_delete=ON")
        self.reg.executescript("""
            CREATE TABLE IF NOT EXISTS collections(app TEXT NOT NULL, name TEXT NOT NULL, path TEXT NOT NULL,
                kept INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(app, name));
            CREATE TABLE IF NOT EXISTS shares(app TEXT NOT NULL, name TEXT NOT NULL, reader TEXT NOT NULL,
                PRIMARY KEY(app, name, reader));
            CREATE TABLE IF NOT EXISTS quotas(app TEXT PRIMARY KEY, docs INTEGER NOT NULL, bytes INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v TEXT);""")
        os.chmod(self.root / "registry.db", 0o600)

    # ------------------------------------------------------------------ registry helpers
    def _row(self, app: str, name: str):
        return self.reg.execute("SELECT path, kept FROM collections WHERE app=? AND name=?", (app, name)).fetchone()

    def _store(self, app: str, name: str) -> Store:
        key = (app, name)
        st = self._stores.get(key)
        if st is None:
            row = self._row(app, name)
            if row is None:
                raise UnknownCollection(f"no collection {name!r}")
            self._check_location(app, Path(row[0]))
            st = Store(Path(row[0]))
            self._stores[key] = st
            self._queues.setdefault(key, OrderedDict())
            self._ver.setdefault(key, 0)
        return st

    def _each(self):
        """(app, name, store) of every collection that can be opened; a broken one is skipped."""
        for app, name in self.reg.execute("SELECT app, name FROM collections").fetchall():
            try:
                yield app, name, self._store(app, name)
            except SearchError:
                continue

    def _bump(self, key) -> None:
        self._ver[key] = self._ver.get(key, 0) + 1
        for k in [k for k in self._cache if k[:2] == key]:
            del self._cache[k]

    def _touch_owner(self, app: str) -> None:
        self.reg.execute("UPDATE collections SET kept=0 WHERE app=? AND kept=1", (app,))

    def _resolve(self, caller: str, ref: str, *, write: bool) -> tuple[str, str, Store]:
        """Find a collection for a caller. Another app's collection is `owner:name` and exists for
        the caller only if shared (FR-010); otherwise the reason is always 'unknown collection'."""
        if not isinstance(ref, str):
            raise InvalidArgument("collection reference must be a string")
        if ":" in ref:
            owner, name = ref.split(":", 1)
        else:
            owner, name = caller, ref
        if not APP_RE.match(owner or "") or not NAME_RE.match(name or ""):
            raise UnknownCollection("no such collection")
        row = self._row(owner, name)
        if owner == caller:
            if row is None:
                raise UnknownCollection(f"no collection {name!r}")
            self._touch_owner(owner)
            return owner, name, self._store(owner, name)
        shared = self.reg.execute("SELECT 1 FROM shares WHERE app=? AND name=? AND reader=?", (owner, name, caller)).fetchone()
        if row is None or not shared or row[1]:
            raise UnknownCollection("no such collection")
        if write:
            raise NotYours("this collection is shared with you for reading only")
        return owner, name, self._store(owner, name)

    # ------------------------------------------------------------------ quotas
    def quota(self, app: str) -> tuple[int, int]:
        r = self.reg.execute("SELECT docs, bytes FROM quotas WHERE app=?", (app,)).fetchone()
        return (r[0], r[1]) if r else (LIMITS["default_quota_documents"], LIMITS["default_quota_index_bytes"])

    def _usage(self, app: str) -> tuple[int, int]:
        docs = bytes_ = 0
        for a, name, st in self._each():
            if a != app:
                continue
            q = self._queues[(app, name)]
            docs += st.count_docs() + len([i for i in q if st.doc(i) is None])
            bytes_ += st.logical_bytes()
        return docs, bytes_

    def _doc_estimate(self) -> int:
        cur = self.models.current_id()
        dims = 384
        if cur:
            dims = int(self.models.manifests()[cur].get("dims", 384))
        return dims * 2 + 160

    # ------------------------------------------------------------------ collections
    def make_collection(self, app: str, name: str, location: str = "") -> None:
        validate_app(app)
        validate_name(name)
        with self.lock:
            self._check_running()
            self._touch_owner(app)
            if self._row(app, name):
                return  # exists: not an error, changes nothing (FR-001)
            if self.models.current_id() is None:
                raise ModelUnavailable(f"the search model is not installed at {self.models.path}")
            n = self.reg.execute("SELECT count(*) FROM collections WHERE app=?", (app,)).fetchone()[0]
            if n >= LIMITS["max_collections_per_app"]:
                raise OverQuota(f"at most {LIMITS['max_collections_per_app']} collections per app")
            path = self._collection_path(app, name, location)
            st = Store(path)
            st.close()
            self.reg.execute("INSERT INTO collections(app,name,path) VALUES(?,?,?)", (app, name, str(path)))

    def _collection_path(self, app: str, name: str, location: str) -> Path:
        if not location:
            return self.root / "apps" / app / name
        base = self.data_folder(app)
        if base is None:
            raise InvalidArgument("the system names no data folder for this app")
        rel = Path(location)
        if rel.is_absolute() or ".." in rel.parts:
            raise InvalidArgument("the location is a path inside the app's own data folder")
        base = Path(os.path.realpath(base))
        target = Path(os.path.realpath(base / rel))
        if target != base and base not in target.parents:
            raise InvalidArgument("the location is outside the app's data folder")
        final = target / f"search-{name}"
        if final.is_symlink() or Path(os.path.realpath(final)) != final:
            raise InvalidArgument("the location is outside the app's data folder")
        return final

    def _check_location(self, app: str, path: Path) -> None:
        """A collection outside the service's own folder must still be inside its owner's data folder,
        with no link on the way: checked each time it is opened, not only when it was made."""
        if self.root in path.parents:
            return
        base = self.data_folder(app)
        ok = False
        if base is not None:
            base = Path(os.path.realpath(base))
            ok = (base in path.parents and Path(os.path.realpath(path)) == path and not path.is_symlink())
        if not ok:
            raise InvalidArgument("the collection's location is not inside its owner's data folder")

    def remove_collection(self, app: str, name: str) -> None:
        with self.lock:
            owner, name, _ = self._resolve(app, name, write=True)
            self._delete(owner, name)

    def _delete(self, app: str, name: str) -> None:
        key = (app, name)
        row = self._row(app, name)
        if row is None:
            raise UnknownCollection("no such collection")
        st = self._stores.pop(key, None)
        if st:
            st.close()
        self._queues.pop(key, None)
        self._ver.pop(key, None)
        for k in [k for k in self._cache if k[:2] == key]:
            del self._cache[k]
        try:
            self._check_location(app, Path(row[0]))
        except SearchError:
            pass  # a location that is no longer the owner's own is not touched; only the entry goes
        else:
            shutil.rmtree(row[0], ignore_errors=True)
            if self.root in Path(row[0]).parents:
                try:
                    Path(row[0]).parent.rmdir()  # the app's folder under the root when it is now empty
                except OSError:
                    pass
        self.reg.execute("DELETE FROM collections WHERE app=? AND name=?", (app, name))
        self.reg.execute("DELETE FROM shares WHERE app=? AND name=?", (app, name))
        self._notified = {n for n in self._notified if n[:2] != key}

    def list_collections(self, app: str) -> list[str]:
        with self.lock:
            self._touch_owner(app)
            return [r[0] for r in self.reg.execute("SELECT name FROM collections WHERE app=? ORDER BY name", (app,))]

    def list_shared(self, app: str) -> list[str]:
        with self.lock:
            return [f"{o}:{n}" for o, n in self.reg.execute(
                "SELECT s.app, s.name FROM shares s JOIN collections c ON c.app=s.app AND c.name=s.name "
                "WHERE s.reader=? AND c.kept=0 ORDER BY 1,2", (app,))]

    # ------------------------------------------------------------------ sharing (FR-011)
    def share(self, app: str, name: str, reader: str) -> None:
        validate_app(reader)
        with self.lock:
            owner, name, _ = self._own(app, name)
            if reader != owner:
                self.reg.execute("INSERT OR IGNORE INTO shares(app,name,reader) VALUES(?,?,?)", (owner, name, reader))

    def unshare(self, app: str, name: str, reader: str) -> None:
        with self.lock:
            owner, name, _ = self._own(app, name)
            self.reg.execute("DELETE FROM shares WHERE app=? AND name=? AND reader=?", (owner, name, reader))

    def shares(self, app: str, name: str) -> list[str]:
        with self.lock:
            owner, name, _ = self._own(app, name)
            return [r[0] for r in self.reg.execute(
                "SELECT reader FROM shares WHERE app=? AND name=? ORDER BY reader", (owner, name))]

    def _own(self, app: str, name: str):
        # a reader may not share, remove or submit: resolving for writing refuses it
        return self._resolve(app, name, write=True)

    # ------------------------------------------------------------------ documents
    def submit(self, app: str, name: str, docs: list[dict], *, schedule: str = "", reread: bool = False) -> dict:
        """Accept a batch (FR-004): all of it or none. Returns {accepted, skipped}."""
        if schedule:
            sched.validate(schedule)
        with self.lock:
            self._check_running()
            if self.models.current_id() is None:
                raise ModelUnavailable(f"the search model is not installed at {self.models.path}")
            owner, name, st = self._resolve(app, name, write=True)
            key = (owner, name)
            if not isinstance(docs, list) or not docs:
                raise InvalidArgument("a batch has at least one document")
            if len(docs) > LIMITS["max_batch_documents"]:
                raise TextTooLarge(f"at most {LIMITS['max_batch_documents']} documents per batch")
            total = 0
            clean: "OrderedDict[str, tuple[str, str, dict]]" = OrderedDict()
            for n, d in enumerate(docs):
                id_, text = d.get("id"), d.get("text")
                if not isinstance(id_, str) or not id_ or len(id_.encode()) > LIMITS["max_id_bytes"]:
                    raise InvalidArgument(f"document {n}: the id is 1-{LIMITS['max_id_bytes']} bytes")
                if not isinstance(text, str) or not text.strip():
                    raise InvalidArgument(f"document {n}: the text is empty")
                tb = len(text.encode("utf-8", "surrogatepass"))
                if tb > LIMITS["max_text_bytes"]:
                    raise TextTooLarge(f"document {n}: the text is over {LIMITS['max_text_bytes']} bytes")
                total += tb
                lang = d.get("lang") or "unknown"
                if lang != "unknown" and not LANG_RE.match(lang):
                    raise InvalidArgument(f"document {n}: the language is a language tag or 'unknown'")
                meta = validate_meta(d.get("meta") or {})
                clean[id_] = (text, lang, meta)  # a repeated id in one batch: the last wins
            if total > LIMITS["max_batch_bytes"]:
                raise TextTooLarge(f"a batch holds at most {LIMITS['max_batch_bytes']} bytes of text")

            queue = self._queues[key]
            reread_model = st.get("reread_model") if reread else None
            if reread and not reread_model:
                raise InvalidArgument("no re-read is in progress for this collection")
            # quota: the batch is refused whole when it would pass either limit (FR-005)
            read_ids = st.all_ids()
            new_ids = [i for i in clean if i not in read_ids and i not in queue]
            used_docs, used_bytes = self._usage(owner)
            q_docs, q_bytes = self.quota(owner)
            if used_docs + len(new_ids) > q_docs:
                raise OverQuota(f"over the quota of {q_docs} documents for {owner}")
            if used_bytes + len(new_ids) * self._doc_estimate() > q_bytes:
                raise OverQuota(f"over the quota of {q_bytes} bytes of index for {owner}")
            try:
                free = shutil.disk_usage(self.root).free
            except OSError:
                free = 1 << 40
            if free < 8 * 1024 * 1024 + len(new_ids) * self._doc_estimate() * 2:
                raise StorageFull("storage is full; nothing was accepted")

            accepted = skipped = 0
            to_mark = []
            for id_, (text, lang, meta) in clean.items():
                fp = st.fingerprint(text, lang)
                row = st.doc(id_)
                queued = queue.get(id_)
                if reread:
                    if st.vec_fp(reread_model, id_) == fp and queued is None:
                        skipped += 1
                        continue
                    kind = "reread" if (row and row[2] == fp and not (queued and queued.kind == "normal")) else "normal"
                    if queued and queued.kind == "normal" and queued.fp == fp:
                        skipped += 1
                        continue
                else:
                    if queued and queued.fp == fp and queued.meta == meta and queued.lang == lang:
                        skipped += 1
                        continue
                    if row and row[2] == fp:
                        # the text is what was read: no new reading, only metadata and language change
                        if queued:
                            del queue[id_]
                            st.unpend(id_)
                        if row[0] != lang or json.loads(row[1]) != meta:
                            st.update_meta(id_, lang, meta)
                            self._bump(key)
                        skipped += 1
                        continue
                    kind = "normal"
                    if row:
                        # a replacement: the old text's vector, metadata and fingerprint stop answering now
                        st.remove([id_])
                        self._bump(key)
                queue[id_] = Pending(text, lang, meta, fp, schedule, kind)
                queue.move_to_end(id_)
                to_mark.append(id_)
                accepted += 1
            if to_mark:
                st.mark_pending(to_mark)
            return {"accepted": accepted, "skipped": skipped}

    def remove_documents(self, app: str, name: str, ids: list[str]) -> int:
        with self.lock:
            owner, name, st = self._resolve(app, name, write=True)
            key = (owner, name)
            if not isinstance(ids, list):
                raise InvalidArgument("ids must be a list")
            for i in ids:
                self._queues[key].pop(i, None)
            n = st.remove([i for i in ids if isinstance(i, str)])
            self._bump(key)
            return n

    # ------------------------------------------------------------------ state
    def index_state(self, app: str, ref: str) -> dict:
        with self.lock:
            owner, name, st = self._resolve(app, ref, write=False)
            return self._state(owner, name, st)

    def _state(self, owner: str, name: str, st: Store) -> dict:
        key = (owner, name)
        queue = self._queues[key]
        active = st.get("active_model") or ""
        reread = st.get("reread_model") or ""
        lost = len(st.pending_ids() - set(queue))
        s = {"read": st.count_docs(), "waiting": len(queue), "lost": lost, "model": active,
             "rereading": bool(reread), "reread_model": reread,
             "reread_read": st.count_with_model(reread) if reread else 0,
             "resubmit_requested": bool(reread)}
        return s

    def finish_reread(self, app: str, name: str) -> dict:
        """The owner says its resubmission is complete: the collection switches to the new model;
        documents not resubmitted are dropped (Edge cases); the old vectors go."""
        with self.lock:
            owner, name, st = self._resolve(app, name, write=True)
            new = st.get("reread_model")
            if not new:
                raise InvalidArgument("no re-read is in progress for this collection")
            queue = self._queues[(owner, name)]
            if any(p.kind == "reread" for p in queue.values()):
                raise InvalidArgument("resubmitted documents are still waiting to be read")
            dropped = st.drop_without(new)
            st.set("active_model", new)
            st.set("reread_model", None)
            self._bump((owner, name))
            self._notified = {n for n in self._notified if n[:2] != (owner, name)}
            return {"dropped": dropped, "model": new}

    def set_schedule(self, app: str, name: str, schedule: str, override_waiting: bool = False) -> None:
        sched.validate(schedule)
        if schedule == "now":
            raise InvalidArgument("'now' is a mark on a submission, not a collection's schedule")
        with self.lock:
            owner, name, st = self._resolve(app, name, write=True)
            st.set("schedule", schedule)
            if override_waiting:
                for p in self._queues[(owner, name)].values():
                    p.schedule = ""

    # ------------------------------------------------------------------ queries
    def query(self, app: str, ref: str, text: str, limit: int = 0, flt: dict | None = None):
        """-> (results [(id, score, metadata)], index state). Reads the query now, never queued."""
        if not isinstance(text, str) or not text.strip():
            raise InvalidArgument("the query text is empty")
        if len(text.encode("utf-8", "surrogatepass")) > LIMITS["max_query_bytes"]:
            raise TextTooLarge(f"a query is at most {LIMITS['max_query_bytes']} bytes")
        limit = int(limit or LIMITS["default_results"])
        if limit < 1 or limit > LIMITS["max_results"]:
            raise InvalidArgument(f"limit is 1-{LIMITS['max_results']}")
        flt = validate_filter(flt or {})
        with self.lock:
            self._check_running()
            owner, name, st = self._resolve(app, ref, write=False)
            self._last_query = self.mono()
            model_id = st.get("active_model") or self.models.current_id()
            if model_id is None:
                raise ModelUnavailable(f"the search model is not installed at {self.models.path}")
            state = self._state(owner, name, st)
            ids, mat, metas, _ = self._matrix(owner, name, st, model_id)
        if not ids:
            return [], state
        q = self.models.get(model_id).embed([text], "query")[0]
        scores = mat @ q
        if flt:
            keep = np.fromiter((_matches(m, flt) for m in metas), dtype=bool, count=len(metas))
            scores = np.where(keep, scores, -np.inf)
        k = min(limit, len(ids))
        # Equal scores order by document id. Scores that differ only by float rounding (the
        # matrix product sums in another order per CPU and BLAS) count as equal: compare them
        # rounded, and take every candidate tied with the k-th score, not an arbitrary few.
        key = np.round(scores, TIE_DECIMALS)
        if k < len(ids):
            kth = np.partition(-key, k - 1)[k - 1]
            top = np.flatnonzero(-key <= kth)
        else:
            top = np.arange(len(ids))
        order = sorted(top, key=lambda i: (-key[i], ids[i]))[:k]
        res = [(ids[i], float(scores[i]), metas[i]) for i in order if np.isfinite(scores[i])]
        self._last_query = self.mono()
        return res, state

    def _matrix(self, owner: str, name: str, st: Store, model_id: str):
        key = (owner, name, model_id)
        hit = self._cache.get(key)
        if hit and hit[0] == self._ver[(owner, name)]:
            self._cache[key] = (hit[0], hit[1], self.mono())
            return hit[1]
        data = st.matrix(model_id)
        self._cache[key] = (self._ver[(owner, name)], data, self.mono())
        return data

    def release_idle(self) -> None:
        """FR-040: vectors read for queries and the model go after an idle time."""
        with self.lock:
            now = self.mono()
            for k in [k for k, v in self._cache.items() if now - v[2] >= self.cache_idle_s]:
                del self._cache[k]
        self.models.release_idle()

    # ------------------------------------------------------------------ indexing (FR-021)
    def waiting_total(self) -> int:
        with self.lock:
            return sum(len(q) for q in self._queues.values())

    def index_step(self, max_docs: int = 8) -> int:
        """Read up to max_docs waiting documents that may be read now; returns how many.

        Pauses for a moment after a query (yielding to the person's interaction). Embedding runs
        outside the lock, so a query never waits for it.
        """
        with self.lock:
            if self._stopping or self.mono() - self._last_query < self.yield_after_query_s:
                return 0
            now, power = self.clock(), self.power()
            if power.battery_low and not power.charging:
                return 0
            picks: list[tuple[tuple[str, str], str, Pending, list[str]]] = []
            for key, queue in self._queues.items():
                if not queue:
                    continue
                st = self._stores.get(key)
                if st is None:
                    continue
                default = st.get("schedule") or sched.DEFAULT_SCHEDULE
                for id_, p in queue.items():
                    if sched.eligible(p.schedule or default, power, now):
                        targets = self._targets(st, p)
                        if targets:
                            picks.append((key, id_, p, targets))
                    if len(picks) >= max_docs:
                        break
                if len(picks) >= max_docs:
                    break
        if not picks:
            return 0
        # embed outside the lock, per model, all parts of all picked documents together
        vectors: dict[int, dict[str, np.ndarray]] = {i: {} for i in range(len(picks))}
        failed: set[int] = set()
        for mid in sorted({m for *_, t in picks for m in t}):
            try:
                emb = self.models.get(mid)
            except ModelUnavailable:
                failed.update(i for i, pk in enumerate(picks) if mid in pk[3])
                continue
            texts, owners = [], []
            for i, (_, _, p, t) in enumerate(picks):
                if mid in t:
                    for part in split_parts(p.text, emb.max_chars):
                        texts.append(part)
                        owners.append(i)
            vecs = emb.embed(texts, "document")
            for i in {o for o in owners}:
                rows = vecs[[j for j, o in enumerate(owners) if o == i]]
                vectors[i][mid] = normalize(rows.mean(0))
        done = 0
        with self.lock:
            for i, (key, id_, p, targets) in enumerate(picks):
                if i in failed:
                    continue
                queue = self._queues.get(key)
                st = self._stores.get(key)
                if queue is None or st is None or queue.get(id_) is not p:
                    continue  # replaced or removed while it was being read
                if st.get("active_model") is None:
                    st.set("active_model", targets[0] if p.kind == "normal" else self.models.current_id())
                if p.kind == "reread":
                    st.put(id_, p.lang, p.meta, p.fp, vectors[i], set_doc=False)
                else:
                    st.put(id_, p.lang, p.meta, p.fp, vectors[i])
                del queue[id_]
                self._bump(key)
                done += 1
        return done

    def _targets(self, st: Store, p: Pending) -> list[str]:
        active = st.get("active_model") or self.models.current_id()
        reread = st.get("reread_model")
        if p.kind == "reread":
            return [reread] if reread else []
        out = [active]
        if reread:
            out.append(reread)
        return out

    # ------------------------------------------------------------------ models (FR-022, FR-023)
    def check_models(self) -> list[tuple[str, str]]:
        """Compare each collection's model with the system's current one; ask owners to resubmit.

        Returns the (app, collection) pairs the owner was asked about this time."""
        asked = []
        with self.lock:
            cur = self.models.current_id()
            if cur is None:
                return asked
            for app, name, st in self._each():
                active = st.get("active_model")
                if active is None or active == cur:
                    continue
                if st.get("reread_model") != cur:
                    st.set("reread_model", cur)
                    with st.lock:  # a model skipped on the way: its vectors are not needed
                        st.db.execute("DELETE FROM vec WHERE model NOT IN (?, ?)", (active, cur))
                    self._bump((app, name))
                    self._notified.discard((app, name, cur))
                if (app, name, cur) not in self._notified:
                    self._notified.add((app, name, cur))
                    asked.append((app, name))
        for app, name in asked:
            try:
                self.notify(app, name, "model")
            except Exception:
                pass  # an owner that cannot be reached keeps working with the old model
        return asked

    def lost_pending(self) -> list[tuple[str, str, int]]:
        """Collections with ids submitted but not read before a restart: the text is gone (FR-014)."""
        out = []
        with self.lock:
            for app, name, st in self._each():
                lost = len(st.pending_ids() - set(self._queues[(app, name)]))
                if lost:
                    out.append((app, name, lost))
        return out

    def models_in_use(self) -> list[str]:
        with self.lock:
            used: set[str] = set()
            for app, name, st in self._each():
                used |= st.models_in_use()
                for k in ("active_model", "reread_model"):
                    if st.get(k):
                        used.add(st.get(k))
            return sorted(used)

    # ------------------------------------------------------------------ admin (settings, FR-011, FR-013)
    def list_all(self) -> list[dict]:
        with self.lock:
            out = []
            for app, name, kept in self.reg.execute("SELECT app, name, kept FROM collections ORDER BY app, name").fetchall():
                try:
                    st = self._store(app, name)
                except SearchError:
                    out.append({"app": app, "name": name, "documents": 0, "bytes": 0, "kept": bool(kept),
                                "shared_with": [], "state": {"read": 0, "waiting": 0, "lost": 0, "model": "",
                                                             "rereading": False, "reread_model": "",
                                                             "reread_read": 0, "resubmit_requested": False}})
                    continue
                s = self._state(app, name, st)
                out.append({"app": app, "name": name, "documents": s["read"] + s["waiting"],
                            "bytes": st.logical_bytes(), "kept": bool(kept),
                            "shared_with": [r[0] for r in self.reg.execute(
                                "SELECT reader FROM shares WHERE app=? AND name=? ORDER BY reader", (app, name))],
                            "state": s})
            return out

    def admin_delete(self, app: str, name: str) -> None:
        with self.lock:
            self._delete(validate_app(app), validate_name(name))

    def admin_state(self, app: str, name: str) -> dict:
        with self.lock:
            if self._row(app, name) is None:
                raise UnknownCollection("no such collection")
            return self._state(app, name, self._store(app, name))

    def set_quota(self, app: str, docs: int, bytes_: int) -> None:
        validate_app(app)
        with self.lock:
            if docs <= 0 and bytes_ <= 0:
                self.reg.execute("DELETE FROM quotas WHERE app=?", (app,))
                return
            d0, b0 = self.quota(app)
            self.reg.execute("INSERT INTO quotas(app,docs,bytes) VALUES(?,?,?) ON CONFLICT(app) DO UPDATE "
                             "SET docs=excluded.docs, bytes=excluded.bytes",
                             (app, docs if docs > 0 else d0, bytes_ if bytes_ > 0 else b0))

    def app_removed(self, app: str, keep: bool) -> int:
        """The system removed an app (FR-013): its collections go, or wait unreadable."""
        validate_app(app)
        with self.lock:
            names = [r[0] for r in self.reg.execute("SELECT name FROM collections WHERE app=?", (app,)).fetchall()]
            if keep:
                self.reg.execute("UPDATE collections SET kept=1 WHERE app=?", (app,))
                for n in names:
                    self._queues.get((app, n), OrderedDict()).clear()  # waiting text is dropped with the app
            else:
                for n in names:
                    self._delete(app, n)
                self.reg.execute("DELETE FROM quotas WHERE app=?", (app,))
                self.reg.execute("DELETE FROM shares WHERE reader=?", (app,))
            return len(names)

    # ------------------------------------------------------------------ maintenance (FR-016)
    def maintenance(self, only_dirty: bool = False) -> None:
        """Reclaim the space of removed documents (FR-016). only_dirty: just what was changed, for
        the moment before the service exits (it may not run again for a day)."""
        with self.lock:
            for _, _, st in self._each():
                st.maintenance()
            if only_dirty:
                return
            self.reg.execute("VACUUM")
            self.reg.execute("INSERT INTO state(k,v) VALUES('maintenance',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                             (self.clock().isoformat(),))

    def maintenance_due(self, every_s: float = 20 * 3600) -> bool:
        with self.lock:
            r = self.reg.execute("SELECT v FROM state WHERE k='maintenance'").fetchone()
            if not r:
                return True
            return (self.clock() - datetime.fromisoformat(r[0])).total_seconds() >= every_s

    # ------------------------------------------------------------------ lifecycle
    def _check_running(self) -> None:
        if self._stopping:
            raise ServiceStopped("the service is stopping")

    def can_exit(self) -> bool:
        """Nothing waits in memory (it would be lost): the service may stop when idle."""
        with self.lock:
            return self.waiting_total() == 0

    def stop(self) -> None:
        with self.lock:
            self._stopping = True
            for st in self._stores.values():
                try:
                    st.close()
                except sqlite3.Error:
                    pass
            self._stores.clear()
            self.reg.close()
