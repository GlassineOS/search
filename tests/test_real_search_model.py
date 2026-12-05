# SPDX-License-Identifier: GPL-2.0-or-later
"""The real model of the search service on the recorded en/de set (SC-004, FR-008).

Gated like test_real_models.py: set GLASSINE_SEARCH_TEST_MODELS to a models directory made by
tools/make-search-model.py (`make check-search-model` does both).
"""
import json
import os
import time
from datetime import datetime
from pathlib import Path

import pytest
from search_helpers import doc

from glassine_search.engine import Engine
from glassine_search.model import ModelStore
from glassine_search.schedule import PowerState

MODELS = os.environ.get("GLASSINE_SEARCH_TEST_MODELS")
pytestmark = pytest.mark.skipif(not MODELS, reason="GLASSINE_SEARCH_TEST_MODELS not set")

PAIRS = json.loads((Path(__file__).parent / "fixtures" / "search_pairs.json").read_text(encoding="utf-8"))["pairs"]
# The plan's bar (measured on this set with the chosen model, then rounded down), over the 48
# documents with the query's own left out: the translation is the nearest / among the 3 nearest.
BAR_TOP3 = 0.95
BAR_TOP1 = 0.90


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    ms = ModelStore(Path(MODELS))
    e = Engine(tmp_path_factory.mktemp("real") / "root", ms, power=lambda: PowerState(idle=True),
               yield_after_query_s=0.0)
    e.make_collection("org.example.Alpha", "set")
    docs = []
    for i, (en, de) in enumerate(PAIRS):
        docs += [doc(f"en{i}", en, "en"), doc(f"de{i}", de, "de")]
    e.submit("org.example.Alpha", "set", docs)
    t = time.time()
    while e.index_step(8):
        pass
    e.index_seconds = time.time() - t
    yield e
    e.stop()


def test_english_and_german_find_each_other(engine):
    """Ask with each sentence; its own document is rank 1 by construction and left out, then the
    translation (the other language's document of the pair) must be near the top of the rest."""
    top1 = top3 = n = 0
    for i, (en, de) in enumerate(PAIRS):
        for q, own, want in ((en, f"en{i}", f"de{i}"), (de, f"de{i}", f"en{i}")):
            res = [r[0] for r in engine.query("org.example.Alpha", "set", q, 10)[0] if r[0] != own]
            top1 += res[0] == want
            top3 += want in res[:3]
            n += 1
    print(f"translation at rank 1: {top1 / n:.3f}, in the first 3: {top3 / n:.3f} of {n} queries")
    assert top3 / n >= BAR_TOP3, top3 / n
    assert top1 / n >= BAR_TOP1, top1 / n


def test_the_model_says_what_it_covers(engine):
    d = engine.models.describe()
    assert {"en", "de"} <= set(d["languages"]) and d["current"]


def test_a_query_over_ten_thousand_documents_is_fast_enough(engine):
    # FR-007 on the host (the device figure is owed): 10,000 stored vectors, brute force
    import numpy as np
    st = engine._store("org.example.Alpha", "set")
    mid = st.get("active_model")
    ids, mat, metas, _ = st.matrix(mid)
    big = np.tile(mat, (10000 // len(ids) + 1, 1))[:10000]
    q = engine.models.get(mid).embed(["a question about the garden"], "query")[0]
    t = time.time()
    scores = big @ q
    np.argpartition(-scores, 10)[:10]
    assert time.time() - t < 0.5
