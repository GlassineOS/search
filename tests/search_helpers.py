# SPDX-License-Identifier: GPL-2.0-or-later
"""Test material for the search service: a stand-in model with known vectors, fake clock and power."""
from __future__ import annotations

import re
import zlib
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from glassine_search.engine import Engine
from glassine_search.model import Embedder, ModelStore
from glassine_search.schedule import PowerState

# Invented, neutral concepts, one row per concept: the words in English and German that mean it.
CONCEPTS = [
    ("garden", "gardens", "garten", "gärten"),
    ("train", "trains", "zug", "züge", "bahn"),
    ("bread", "bakery", "brot", "bäckerei"),
    ("river", "rivers", "fluss", "flüsse"),
    ("winter", "snow", "schnee"),
    ("kitchen", "kitchens", "küche", "küchen"),
    ("music", "song", "musik", "lied"),
    ("mountain", "mountains", "berg", "berge"),
    ("letter", "letters", "brief", "briefe"),
    ("window", "windows", "fenster"),
    ("apple", "apples", "apfel", "äpfel"),
    ("bicycle", "bike", "fahrrad", "rad"),
]
WORD_AXIS = {w: i for i, row in enumerate(CONCEPTS) for w in row}
NOISE_AXES = 20
DIMS = len(CONCEPTS) + NOISE_AXES


class StandIn(Embedder):
    """Bag of concepts: a word of a concept lights its axis (English and German alike), any other
    word lights one of a few noise axes at low weight. Vectors are known and the language of a
    word does not matter, as a good multilingual model behaves."""
    dims = DIMS
    max_chars = 200

    def __init__(self, id_="standin-1", flip=False):
        self.id = id_
        self.flip = flip
        self.calls = 0

    def embed(self, texts, kind):
        self.calls += len(texts)
        out = np.zeros((len(texts), DIMS), np.float32)
        for i, t in enumerate(texts):
            for w in re.findall(r"\w+", t.lower()):
                if w in WORD_AXIS:
                    out[i, WORD_AXIS[w]] += 1.0
                else:
                    out[i, len(CONCEPTS) + zlib.crc32(w.encode()) % NOISE_AXES] += 0.15
        if self.flip:  # a "new model": the same meaning on other axes
            out = out[:, ::-1].copy()
        n = np.linalg.norm(out, axis=1, keepdims=True)
        out[n[:, 0] == 0, 0] = 1e-3
        return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-12)


class World:
    """An engine with a fake clock, controllable power state, and a record of owner notifications."""

    def __init__(self, tmp: Path, *, models=None, **kw):
        self.now = datetime(2026, 3, 14, 10, 0)
        self.power = PowerState()
        self.mono = 0.0
        self.notified: list[tuple[str, str, str]] = []
        self.models = models or ModelStore(tmp / "no-models")
        if models is None:
            self.models.register(StandIn(), 1)
        self.root = tmp / "root"
        self.data = tmp / "data"
        self.data.mkdir(exist_ok=True)
        self.kw = kw
        self.engine = self._engine()

    def _engine(self) -> Engine:
        return Engine(self.root, self.models, clock=lambda: self.now, power=lambda: self.power,
                      mono=lambda: self.mono, data_folder=self._folder,
                      notify=lambda a, n, r: self.notified.append((a, n, r)),
                      yield_after_query_s=0.0, **self.kw)

    def _folder(self, app):
        d = self.data / app
        return d if d.is_dir() else None

    def restart(self) -> Engine:
        self.engine.stop()
        self.engine = self._engine()
        return self.engine

    def advance(self, **kw):
        self.now += timedelta(**kw)

    def drain(self, limit=1000):
        n = 0
        while True:
            k = self.engine.index_step(8)
            if not k:
                return n
            n += k
            assert n < limit


def doc(id_, text, lang="en", **meta):
    return {"id": id_, "text": text, "lang": lang, "meta": meta}


def all_bytes(root: Path) -> bytes:
    """Everything the service holds in files under root, concatenated."""
    return b"".join(p.read_bytes() for p in sorted(Path(root).rglob("*")) if p.is_file())
