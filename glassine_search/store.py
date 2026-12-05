# SPDX-License-Identifier: GPL-2.0-or-later
"""Storage of one collection: vectors, ids, metadata, fingerprints. Never document text (FR-014).

One SQLite file per collection with ``secure_delete`` on (deleted content is overwritten at
once) and the rollback journal in DELETE mode (no write-ahead log that could hold removed rows).
``maintenance()`` vacuums, which returns freed space (FR-016).

Tables
  meta(k, v)                     salt, active_model, reread_model, schedule, dirty
  docs(id, lang, meta, fp)       one row per document that has been read
  vec(model, id, fp, v)          float16 unit vector per model (two models side by side
                                 while a re-read runs, FR-022); fp = the fingerprint of the
                                 content that vector was made from
  pending(id)                    ids submitted but not read yet: ids only, the text waits in
                                 memory (FR-014; after a restart these are "lost" and the
                                 owner is asked to resubmit)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
from pathlib import Path

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS docs(id TEXT PRIMARY KEY, lang TEXT NOT NULL, meta TEXT NOT NULL, fp TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vec(model TEXT NOT NULL, id TEXT NOT NULL, fp TEXT NOT NULL, v BLOB NOT NULL,
                               PRIMARY KEY(model, id));
CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY);
"""
DB_NAME = "collection.db"


class Store:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.path = self.dir / DB_NAME
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        os.chmod(self.path, 0o600)
        self.lock = threading.RLock()
        if self.get("salt") is None:
            self.set("salt", os.urandom(16).hex())

    # ---- meta
    def get(self, k: str, default=None):
        with self.lock:
            r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def set(self, k: str, v: str | None) -> None:
        with self.lock:
            if v is None:
                self.db.execute("DELETE FROM meta WHERE k=?", (k,))
            else:
                self.db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def fingerprint(self, text: str, lang: str) -> str:
        """Keyed per collection, so the stored value says nothing about the text to anyone else."""
        key = bytes.fromhex(self.get("salt"))
        return hmac.new(key, (lang + "\0" + text).encode("utf-8"), hashlib.sha256).hexdigest()[:32]

    # ---- documents
    def doc(self, id_: str):
        with self.lock:
            return self.db.execute("SELECT lang, meta, fp FROM docs WHERE id=?", (id_,)).fetchone()

    def vec_fp(self, model: str, id_: str) -> str | None:
        with self.lock:
            r = self.db.execute("SELECT fp FROM vec WHERE model=? AND id=?", (model, id_)).fetchone()
        return r[0] if r else None

    def put(self, id_: str, lang: str, meta: dict, fp: str, vectors: dict[str, np.ndarray],
            *, set_doc: bool = True) -> None:
        """Write a read document: its row and one vector per model given (one transaction)."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                if set_doc:
                    self.db.execute("INSERT INTO docs(id,lang,meta,fp) VALUES(?,?,?,?) "
                                    "ON CONFLICT(id) DO UPDATE SET lang=excluded.lang, meta=excluded.meta, fp=excluded.fp",
                                    (id_, lang, json.dumps(meta, sort_keys=True), fp))
                for model, v in vectors.items():
                    self.db.execute("INSERT INTO vec(model,id,fp,v) VALUES(?,?,?,?) "
                                    "ON CONFLICT(model,id) DO UPDATE SET fp=excluded.fp, v=excluded.v",
                                    (model, id_, fp, np.asarray(v, np.float16).tobytes()))
                self.db.execute("DELETE FROM pending WHERE id=?", (id_,))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def update_meta(self, id_: str, lang: str, meta: dict) -> None:
        with self.lock:
            self.db.execute("UPDATE docs SET lang=?, meta=? WHERE id=?", (lang, json.dumps(meta, sort_keys=True), id_))
            self.db.execute("DELETE FROM pending WHERE id=?", (id_,))

    def unpend(self, id_: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM pending WHERE id=?", (id_,))

    def remove(self, ids: list[str]) -> int:
        n = 0
        with self.lock:
            self.db.execute("BEGIN")
            for i in ids:
                n += self.db.execute("DELETE FROM docs WHERE id=?", (i,)).rowcount
                self.db.execute("DELETE FROM vec WHERE id=?", (i,))
                self.db.execute("DELETE FROM pending WHERE id=?", (i,))
            self.db.execute("COMMIT")
            if ids:
                self.set("dirty", "1")
        return n

    def mark_pending(self, ids: list[str]) -> None:
        with self.lock:
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR IGNORE INTO pending(id) VALUES(?)", [(i,) for i in ids])
            self.db.execute("COMMIT")

    def pending_ids(self) -> set[str]:
        with self.lock:
            return {r[0] for r in self.db.execute("SELECT id FROM pending")}

    def count_docs(self) -> int:
        with self.lock:
            return self.db.execute("SELECT count(*) FROM docs").fetchone()[0]

    def all_ids(self) -> set[str]:
        with self.lock:
            return {r[0] for r in self.db.execute("SELECT id FROM docs")}

    def logical_bytes(self) -> int:
        """What the collection's rows hold: the quota's measure of index size (FR-005)."""
        with self.lock:
            a = self.db.execute("SELECT coalesce(sum(length(id)+length(lang)+length(meta)+length(fp)+32),0) FROM docs").fetchone()[0]
            b = self.db.execute("SELECT coalesce(sum(length(id)+length(fp)+length(v)+length(model)+32),0) FROM vec").fetchone()[0]
        return a + b

    def matrix(self, model: str):
        """-> (ids, float32 matrix, [metadata dicts], [lang]) of the documents with a vector of model."""
        with self.lock:
            rows = self.db.execute(
                "SELECT d.id, d.lang, d.meta, v.v FROM vec v JOIN docs d ON d.id=v.id WHERE v.model=? ORDER BY d.id",
                (model,)).fetchall()
        if not rows:
            return [], np.zeros((0, 0), np.float32), [], []
        ids = [r[0] for r in rows]
        langs = [r[1] for r in rows]
        metas = [json.loads(r[2]) for r in rows]
        m = np.stack([np.frombuffer(r[3], dtype=np.float16) for r in rows]).astype(np.float32)
        return ids, m, metas, langs

    def count_with_model(self, model: str) -> int:
        with self.lock:
            return self.db.execute("SELECT count(*) FROM vec WHERE model=?", (model,)).fetchone()[0]

    def models_in_use(self) -> set[str]:
        with self.lock:
            return {r[0] for r in self.db.execute("SELECT DISTINCT model FROM vec")}

    def drop_without(self, model: str) -> int:
        """End of a re-read: documents without a vector of `model` go; vectors of other models go."""
        with self.lock:
            self.db.execute("BEGIN")
            n = self.db.execute("DELETE FROM docs WHERE id NOT IN (SELECT id FROM vec WHERE model=?)", (model,)).rowcount
            self.db.execute("DELETE FROM vec WHERE model<>? OR id NOT IN (SELECT id FROM docs)", (model,))
            self.db.execute("COMMIT")
            self.set("dirty", "1")
        return n

    def maintenance(self) -> None:
        with self.lock:
            if self.get("dirty") == "1":
                self.db.execute("VACUUM")
                self.set("dirty", None)

    def close(self) -> None:
        with self.lock:
            self.db.close()
