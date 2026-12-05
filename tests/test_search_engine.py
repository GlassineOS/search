# SPDX-License-Identifier: GPL-2.0-or-later
"""The search service's core at host level (spec 001, Acceptance): stand-in model, fake clock."""
import json
import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from search_helpers import CONCEPTS, DIMS, StandIn, World, all_bytes, doc

from glassine_search import errors as E
from glassine_search.engine import split_parts
from glassine_search.model import ModelStore
from glassine_search.schedule import PowerState

A, B = "org.example.Alpha", "org.example.Beta"
IDLE = PowerState(idle=True)


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path)
    w.power = IDLE
    yield w
    w.engine.stop()


def fill(w, app=A, name="notes", docs=None):
    w.engine.make_collection(app, name)
    docs = docs or [doc("g1", "the garden in winter"), doc("t1", "a train along the river", "en"),
                    doc("b1", "bread from the bakery", "en"), doc("g2", "Der Garten im Schnee", "de")]
    w.engine.submit(app, name, docs)
    w.drain()


# ---------------------------------------------------------------- privacy (Scenario 3, FR-010/011, SC-002)
def test_a_collection_is_invisible_to_other_apps(w):
    fill(w)
    e = w.engine
    assert e.list_collections(B) == []
    attempts = [lambda: e.query(B, f"{A}:notes", "garden"), lambda: e.index_state(B, f"{A}:notes"),
                lambda: e.submit(B, f"{A}:notes", [doc("x", "garden")]),
                lambda: e.remove_documents(B, f"{A}:notes", ["g1"]),
                lambda: e.remove_collection(B, f"{A}:notes"), lambda: e.share(B, f"{A}:notes", B),
                lambda: e.shares(B, f"{A}:notes")]
    msgs = set()
    for f in attempts:
        with pytest.raises(E.UnknownCollection) as ei:
            f()
        msgs.add(str(ei.value))
    assert len(msgs) == 1  # the same words as for a collection that does not exist
    with pytest.raises(E.UnknownCollection) as ei:
        e.query(B, "org.example.Nobody:nothing", "garden")
    assert str(ei.value) in msgs
    # the same name in B's own namespace is another collection
    e.make_collection(B, "notes")
    assert e.query(B, "notes", "garden")[0] == []
    assert e.query(A, "notes", "garden")[0]


def test_sharing_is_read_only_and_withdrawn_at_once(w):
    fill(w)
    e = w.engine
    e.share(A, "notes", B)
    assert e.list_shared(B) == [f"{A}:notes"] and e.shares(A, "notes") == [B]
    res, st = e.query(B, f"{A}:notes", "garden")
    assert res and st["read"] == 4
    assert e.index_state(B, f"{A}:notes")["read"] == 4
    for f in (lambda: e.submit(B, f"{A}:notes", [doc("x", "garden")]),
              lambda: e.remove_documents(B, f"{A}:notes", ["g1"]),
              lambda: e.remove_collection(B, f"{A}:notes"),
              lambda: e.share(B, f"{A}:notes", "org.example.Gamma"),
              lambda: e.unshare(B, f"{A}:notes", B),
              lambda: e.set_schedule(B, f"{A}:notes", "idle")):
        with pytest.raises(E.NotYours):
            f()
    e.unshare(A, "notes", B)
    with pytest.raises(E.UnknownCollection):
        e.query(B, f"{A}:notes", "garden")
    assert e.list_shared(B) == []


# ---------------------------------------------------------------- queries (Scenario 1, FR-006, FR-009)
def test_query_ranks_with_scores_metadata_and_state(w):
    fill(w, docs=[doc("g1", "the garden in winter", day="2026-01-05", n=3, tag="a"),
                  doc("t1", "a train along the river", day="2026-02-10", n=7),
                  doc("b1", "bread from the bakery", day="2026-03-01", n=9)])
    res, st = w.engine.query(A, "notes", "garden snow", 3)
    assert [r[0] for r in res][0] == "g1"
    assert res[0][1] > res[1][1] >= res[2][1]
    assert res[0][2] == {"day": "2026-01-05", "n": 3, "tag": "a"}
    assert st["read"] == 3 and st["waiting"] == 0 and st["model"] == "standin-1"
    assert len(res) == 3
    assert len(w.engine.query(A, "notes", "garden", 2)[0]) == 2
    assert all(len(r) == 3 for r in res)  # (id, score, metadata): no text


def test_narrowing_keeps_the_ranking_minus_excluded(w):
    docs = [doc(f"d{i}", f"{CONCEPTS[i % 5][0]} {CONCEPTS[(i + 1) % 5][0]} number {i}",
                day=f"2026-03-{10 + i:02d}", n=i, kind="x" if i % 2 else "y") for i in range(10)]
    fill(w, docs=docs)
    full = [r[0] for r in w.engine.query(A, "notes", "garden train bread", 20)[0]]
    cases = [({"kind": "x"}, lambda m: m["kind"] == "x"),
             ({"n": {"gte": 3, "lt": 8}}, lambda m: 3 <= m["n"] < 8),
             ({"day": {"gte": "2026-03-12", "lte": "2026-03-16"}, "kind": "y"},
              lambda m: "2026-03-12" <= m["day"] <= "2026-03-16" and m["kind"] == "y"),
             ({"n": {"eq": 4}}, lambda m: m["n"] == 4)]
    metas = {d["id"]: d["meta"] for d in docs}
    for flt, pred in cases:
        got = [r[0] for r in w.engine.query(A, "notes", "garden train bread", 20, flt)[0]]
        assert got == [i for i in full if pred(metas[i])], flt
    # a field of another type, or a missing one, excludes
    assert w.engine.query(A, "notes", "garden", 20, {"n": "3"})[0] == []
    assert w.engine.query(A, "notes", "garden", 20, {"nofield": 1})[0] == []


def test_english_and_german_find_each_other(w):
    pairs = [(c[0], c[2]) for c in CONCEPTS]
    docs = []
    for en, de in pairs[:6]:
        docs.append(doc(f"en-{en}", f"my {en} today", "en"))
        docs.append(doc(f"de-{en}", f"mein {de} heute", "de"))
    fill(w, docs=docs)
    for en, de in pairs[:6]:
        # the same meaning in the other language is the nearest result: a hint, not a filter
        top = [r[0] for r in w.engine.query(A, "notes", f"{de}", 2)[0]]
        assert set(top) == {f"en-{en}", f"de-{en}"}
        top = [r[0] for r in w.engine.query(A, "notes", f"{en}", 2)[0]]
        assert set(top) == {f"en-{en}", f"de-{en}"}


def test_a_query_before_anything_is_read(w):
    w.engine.make_collection(A, "notes")
    res, st = w.engine.query(A, "notes", "garden")
    assert res == [] and st["read"] == 0 and st["waiting"] == 0
    w.engine.submit(A, "notes", [doc("g1", "garden")])
    res, st = w.engine.query(A, "notes", "garden")  # accepted, not yet read
    assert res == [] and st["waiting"] == 1


def test_same_text_under_two_ids_gives_two_documents(w):
    fill(w, docs=[doc("one", "the garden"), doc("two", "the garden")])
    assert {r[0] for r in w.engine.query(A, "notes", "garden")[0]} == {"one", "two"}


# ---------------------------------------------------------------- replace and remove (Scenario 5, FR-003/016, SC-003)
def test_replace_answers_with_the_new_text_only(w):
    fill(w, docs=[doc("x", "garden garden garden"), doc("y", "bread")])
    w.engine.submit(A, "notes", [doc("x", "train and river")])
    w.drain()
    top = w.engine.query(A, "notes", "garden", 5)[0]
    assert all(r[0] != "x" or r[1] < 0.1 for r in top)
    assert w.engine.query(A, "notes", "train river", 1)[0][0][0] == "x"
    assert w.engine.index_state(A, "notes")["read"] == 2


def test_a_replaced_document_stops_answering_at_once(w):
    fill(w, docs=[doc("x", "garden garden", day="2026-01-01"), doc("y", "bread")])
    e = w.engine
    st = e._store(A, "notes")
    old_fp = st.fingerprint("garden garden", "en")
    e.submit(A, "notes", [doc("x", "train and river", day="2026-02-02")])
    # not read yet: the old text's vector, metadata and fingerprint no longer answer or exist
    assert [r[0] for r in e.query(A, "notes", "garden", 10)[0]] == ["y"]
    state = e.index_state(A, "notes")
    assert state["read"] == 1 and state["waiting"] == 1
    assert st.doc("x") is None and st.vec_fp("standin-1", "x") is None
    assert old_fp.encode() not in all_bytes(w.root) and b"2026-01-01" not in all_bytes(w.root)
    w.drain()
    assert e.query(A, "notes", "train river", 1)[0][0][:1] == ("x",)
    assert e.query(A, "notes", "train river", 1)[0][0][2] == {"day": "2026-02-02"}
    assert e.index_state(A, "notes")["read"] == 2


def test_unchanged_text_is_not_read_again_but_metadata_updates(w):
    fill(w, docs=[doc("x", "the garden", day="2026-01-01")])
    emb = w.models.get("standin-1")
    before = emb.calls
    r = w.engine.submit(A, "notes", [doc("x", "the garden", day="2026-02-02")])
    assert r == {"accepted": 0, "skipped": 1}
    assert w.drain() == 0 and emb.calls == before
    assert w.engine.query(A, "notes", "garden")[0][0][2] == {"day": "2026-02-02"}


def test_no_text_is_stored_and_removal_leaves_no_trace(w):
    secret = ["zorblax quintessence", "marmalade wombat tuesday", "velvet cartographer"]
    ids = ["k-10001", "k-20002", "k-30003"]
    w.engine.make_collection(A, "notes")
    docs = [doc(i, f"{t} garden", day=f"meta-{i}") for i, t in zip(ids, secret)]
    w.engine.submit(A, "notes", docs)
    texts = [t.encode() for t in secret] + [b"zorblax", b"wombat", b"cartographer"]

    def scan(root):
        blob = all_bytes(root)
        assert not any(t in blob for t in texts), "document text found in a file"
        return blob

    scan(w.root)  # accepted, waiting in memory
    w.drain()
    blob = scan(w.root)
    assert all(i.encode() in blob for i in ids)  # ids and metadata are kept (FR-014)
    fps = [w.engine._store(A, "notes").fingerprint(f"{t} garden", "en") for t in secret]
    assert all(f.encode() in blob for f in fps)
    # replace one, remove one: after maintenance nothing of the old is in storage
    w.engine.submit(A, "notes", [doc(ids[0], "bread and river", day="meta-new")])
    w.drain()
    w.engine.remove_documents(A, "notes", [ids[1]])
    w.engine.maintenance()
    blob = scan(w.root)
    assert ids[1].encode() not in blob and b"meta-" + ids[1].encode() not in blob
    assert fps[1].encode() not in blob and fps[0].encode() not in blob
    assert ids[0].encode() in blob and b"meta-new" in blob and b"meta-k-10001" not in blob
    # removing the collection takes the files
    w.engine.remove_collection(A, "notes")
    w.engine.maintenance()
    blob = scan(w.root)
    assert all(i.encode() not in blob for i in ids) and all(f.encode() not in blob for f in fps)
    assert not list((w.root / "apps").rglob("collection.db"))
    with pytest.raises(E.UnknownCollection):
        w.engine.query(A, "notes", "garden")


def test_removed_documents_are_gone_for_later_queries_at_once(w):
    fill(w)
    w.engine.remove_documents(A, "notes", ["g1"])
    assert "g1" not in [r[0] for r in w.engine.query(A, "notes", "garden", 10)[0]]
    w.engine.submit(A, "notes", [doc("later", "garden")])
    w.engine.remove_documents(A, "notes", ["later"])  # removed while waiting
    assert w.drain() == 0


# ---------------------------------------------------------------- indexing (Scenario 4, FR-021, SC-005)
def test_documents_wait_for_idle_or_charging(w):
    w.power = PowerState()  # in use, on the battery
    fill_docs = [doc(f"d{i}", "garden") for i in range(5)]
    w.engine.make_collection(A, "notes")
    w.engine.submit(A, "notes", fill_docs)
    assert w.drain() == 0
    res, st = w.engine.query(A, "notes", "garden")
    assert res == [] and st["waiting"] == 5 and st["read"] == 0
    w.power = PowerState(charging=True)
    assert w.drain() == 5
    assert w.engine.index_state(A, "notes")["waiting"] == 0


def test_schedules_and_the_urgent_mark(w):
    e = w.engine
    e.make_collection(A, "notes")
    e.submit(A, "notes", [doc("idle1", "garden")], schedule="idle")
    e.submit(A, "notes", [doc("chg1", "train")], schedule="charging")
    e.submit(A, "notes", [doc("night1", "bread")], schedule="at:02:00")
    e.submit(A, "notes", [doc("urgent1", "river")], schedule="now")
    e.submit(A, "notes", [doc("default1", "music")])
    # in use on the battery: only the urgent one
    w.power = PowerState()
    assert w.drain() == 1 and set(e.query(A, "notes", "river")[0][0][:1]) == {"urgent1"}
    # idle on the battery: idle + default; "charging" and the time of day (10:00 >= 02:00) too:
    w.power = PowerState(idle=True)
    assert w.drain() == 3  # idle1, night1, default1
    assert e.index_state(A, "notes")["waiting"] == 1  # chg1 waits for a charger
    w.power = PowerState(charging=True)
    assert w.drain() == 1


def test_time_of_day_and_low_battery_pause(w):
    e = w.engine
    e.make_collection(A, "notes")
    e.submit(A, "notes", [doc("night1", "bread")], schedule="at:23:30")
    w.power = IDLE
    assert w.drain() == 0
    w.now = datetime(2026, 3, 14, 23, 45)
    w.power = PowerState(idle=True, battery_low=True)
    assert w.drain() == 0  # low battery pauses even on schedule
    e.submit(A, "notes", [doc("u1", "garden")], schedule="now")
    assert w.drain() == 0  # ... and the urgent one
    w.power = PowerState(idle=True, battery_low=True, charging=True)
    assert w.drain() == 2
    w.power = PowerState(idle=True)
    assert e.index_state(A, "notes")["read"] == 2


def test_collection_schedule_and_override(w):
    e = w.engine
    e.make_collection(A, "notes")
    e.set_schedule(A, "notes", "charging")
    e.submit(A, "notes", [doc("a", "garden")])
    e.submit(A, "notes", [doc("b", "train")], schedule="idle")
    w.power = IDLE
    assert w.drain() == 1  # b (its own schedule); a waits for a charger
    e.set_schedule(A, "notes", "idle")  # changes the default for what waits
    assert w.drain() == 1
    with pytest.raises(E.InvalidArgument):
        e.set_schedule(A, "notes", "now")
    with pytest.raises(E.InvalidArgument):
        e.submit(A, "notes", [doc("c", "x")], schedule="whenever")


def test_indexing_yields_to_a_query_and_works_in_small_batches(tmp_path):
    w = World(tmp_path)
    w.engine.yield_after_query_s = 2.0
    w.power = IDLE
    try:
        w.engine.make_collection(A, "notes")
        w.engine.submit(A, "notes", [doc(f"d{i}", "garden") for i in range(20)])
        assert w.engine.index_step(8) == 8
        w.engine.query(A, "notes", "garden")
        assert w.engine.index_step(8) == 0  # the person is interacting
        w.mono += 3.0
        assert w.engine.index_step(8) == 8
        w.engine.yield_after_query_s = 0
        # a query is answered from what is read so far while indexing is partial
        res, st = w.engine.query(A, "notes", "garden", 100)
        assert len(res) == 16 and st["waiting"] == 4
    finally:
        w.engine.stop()


def test_nothing_is_lost_when_the_device_is_switched_off(w):
    fill(w)
    w.engine.submit(A, "notes", [doc("late", "the bicycle")])  # waiting, never read
    w.engine.submit(A, "notes", [doc("g1", "a window")])  # replaces a read one, not read yet
    w.restart()
    st = w.engine.index_state(A, "notes")
    assert st["read"] == 3 and st["waiting"] == 0 and st["lost"] == 2  # read ones stay read
    assert w.engine.lost_pending() == [(A, "notes", 2)]
    assert w.engine.query(A, "notes", "garden", 3)[0]  # read documents still answer
    assert b"bicycle" not in all_bytes(w.root)
    w.engine.submit(A, "notes", [doc("late", "the bicycle"), doc("g1", "a window")])
    w.drain()
    assert w.engine.index_state(A, "notes")["lost"] == 0


# ---------------------------------------------------------------- model upgrade (Scenario 6, FR-022/023, SC-006)
def test_model_upgrade_rereads_in_the_background(tmp_path):
    ms = ModelStore(tmp_path / "none")
    old, new = StandIn("standin-1"), StandIn("standin-2", flip=True)
    ms.register(old, 1)
    w = World(tmp_path, models=ms)
    w.power = IDLE
    e = w.engine
    try:
        fill(w, docs=[doc("g", "the garden"), doc("t", "a train"), doc("b", "bread")])
        before = [r[0] for r in e.query(A, "notes", "garden train", 3)[0]]
        ms.register(new, 2)  # a system update ships a new model
        assert e.check_models() == [(A, "notes")] and w.notified == [(A, "notes", "model")]
        assert e.check_models() == []  # asked once
        st = e.index_state(A, "notes")
        assert st["rereading"] and st["model"] == "standin-1" and st["reread_model"] == "standin-2"
        # queries keep working on the old vectors; one model per ranking
        assert [r[0] for r in e.query(A, "notes", "garden train", 3)[0]] == before
        # the owner resubmits (documents "g" and "t"; "b" is not resubmitted) and a new one arrives meanwhile
        e.submit(A, "notes", [doc("g", "the garden"), doc("t", "a train")], reread=True)
        e.submit(A, "notes", [doc("n", "the river")])  # ordinary submission during the re-read
        assert e.query(A, "notes", "garden", 3)[0] and e.index_state(A, "notes")["model"] == "standin-1"
        with pytest.raises(E.InvalidArgument):
            e.finish_reread(A, "notes")  # resubmitted documents still wait
        w.drain()
        st = e.index_state(A, "notes")
        assert st["reread_read"] == 3 and st["rereading"]  # g, t and n have new vectors
        # still the old vectors, so the very same ranking as before the upgrade (never a mix)
        assert [r[0] for r in e.query(A, "notes", "garden train", 3)[0]] == before
        assert "b" in before
        r = e.finish_reread(A, "notes")
        assert r == {"dropped": 1, "model": "standin-2"}  # "b" was not resubmitted
        st = e.index_state(A, "notes")
        assert st["model"] == "standin-2" and not st["rereading"] and st["read"] == 3
        assert e.models_in_use() == ["standin-2"]  # the old model is needed by nothing now
        res = e.query(A, "notes", "river", 1)[0]
        assert res[0][0] == "n"
        # the old model's vectors are gone from storage, only the new one's stay
        assert e._store(A, "notes").models_in_use() == {"standin-2"}
    finally:
        e.stop()


def test_tied_scores_order_by_document_id_and_float_noise_does_not_reorder(tmp_path):
    from glassine_search.model import Embedder

    class Flat(Embedder):
        id, dims = "flat", 4

        def embed(self, texts, kind):
            return np.tile(np.array([1, 0, 0, 0], np.float32), (len(texts), 1))

    ms = ModelStore(tmp_path / "none")
    ms.register(Flat(), 1)
    w = World(tmp_path, models=ms)
    try:
        w.engine.make_collection(A, "t")
        st = w.engine._store(A, "t")
        for i in range(5):
            st.put(f"d{i}", "en", {}, "f" * 32, {"flat": np.array([1, 0, 0, 0], np.float32)})
        st.set("active_model", "flat")
        ids, mat, metas, langs = st.matrix("flat")
        # what another CPU or BLAS gives: sums that differ in the last bits (stored vectors are float16)
        mat[:, 0] *= np.array([1 + 2e-7, 1, 1 - 2e-7, 1, 1 + 1e-7], np.float32)
        w.engine._matrix = lambda owner, name, store, model_id: (ids, mat, metas, langs)
        assert [r[0] for r in w.engine.query(A, "t", "x", 5)[0]] == ["d0", "d1", "d2", "d3", "d4"]
        assert [r[0] for r in w.engine.query(A, "t", "x", 3)[0]] == ["d0", "d1", "d2"]  # the cut keeps the order
    finally:
        w.engine.stop()


def test_an_owner_who_never_answers_keeps_the_old_model(tmp_path):
    ms = ModelStore(tmp_path / "none")
    ms.register(StandIn("standin-1"), 1)
    w = World(tmp_path, models=ms)
    w.power = IDLE
    try:
        fill(w)
        ms.register(StandIn("standin-2", flip=True), 2)
        w.engine.check_models()
        w.restart()
        w.engine.check_models()  # the request is repeated after a restart
        assert len(w.notified) == 2
        assert w.engine.query(A, "notes", "garden")[0]
        assert w.engine.models_in_use() == ["standin-1", "standin-2"] or w.engine.models_in_use() == ["standin-1"]
        assert "standin-1" in w.engine.models_in_use()
    finally:
        w.engine.stop()


# ---------------------------------------------------------------- quotas, limits, errors (FR-002/005/031)
def test_document_quota_is_per_app_across_collections(w):
    e = w.engine
    e.set_quota(A, 5, 0)
    e.make_collection(A, "one")
    e.make_collection(A, "two")
    e.submit(A, "one", [doc(f"a{i}", "garden") for i in range(3)])
    with pytest.raises(E.OverQuota):
        e.submit(A, "two", [doc(f"b{i}", "garden") for i in range(3)])  # refused whole
    assert e.index_state(A, "two")["waiting"] == 0
    e.submit(A, "two", [doc("b0", "garden"), doc("b1", "garden")])
    e.submit(A, "one", [doc("a0", "bread")])  # replacing is not growing
    with pytest.raises(E.OverQuota):
        e.submit(A, "one", [doc("a9", "garden")])
    e.make_collection(B, "x")
    e.submit(B, "x", [doc("b", "garden")])  # another app has its own
    e.set_quota(A, 0, 0)
    assert e.quota(A) == (100_000, 200 * 1024 * 1024)


def test_index_byte_quota(w):
    w.engine.make_collection(A, "notes")
    w.engine.set_quota(A, 0, 1500)
    with pytest.raises(E.OverQuota):
        w.engine.submit(A, "notes", [doc(f"d{i}", "garden") for i in range(10)])


def test_size_limits_and_reasons(w):
    e = w.engine
    e.make_collection(A, "notes")
    bad = [
        ([doc("a", "x" * 100_001)], E.TextTooLarge),
        ([doc("a", "")], E.InvalidArgument), ([doc("a", "   \n")], E.InvalidArgument),
        ([doc("", "x")], E.InvalidArgument), ([doc("i" * 257, "x")], E.InvalidArgument),
        ([doc("a", "x", lang="not a tag")], E.InvalidArgument),
        ([doc("a", "x", **{f"f{i}": 1 for i in range(17)})], E.TextTooLarge),
        ([doc("a", "x", s="y" * 257)], E.TextTooLarge),
        ([doc("a", "x", f=[1])], E.InvalidArgument),
        ([doc(f"d{i}", "x") for i in range(501)], E.TextTooLarge),
        ([], E.InvalidArgument),
    ]
    for docs, exc in bad:
        with pytest.raises(exc):
            e.submit(A, "notes", docs)
    # a batch with one bad document is refused whole
    with pytest.raises(E.InvalidArgument):
        e.submit(A, "notes", [doc("ok", "garden"), doc("bad", "")])
    assert e.index_state(A, "notes")["waiting"] == 0
    with pytest.raises(E.TextTooLarge):
        e.query(A, "notes", "x" * 9000)
    with pytest.raises(E.InvalidArgument):
        e.query(A, "notes", "   ")
    with pytest.raises(E.InvalidArgument):
        e.query(A, "notes", "garden", 101)
    with pytest.raises(E.UnknownCollection):
        e.query(A, "missing", "garden")
    with pytest.raises(E.InvalidArgument):
        e.make_collection(A, "bad name!")
    e.make_collection(A, "notes")  # exists: not an error, changes nothing
    assert e.list_collections(A) == ["notes"]


def test_without_a_model_the_service_says_so_plainly(tmp_path):
    w = World(tmp_path)
    w.power = IDLE
    fill(w)
    w.models = ModelStore(tmp_path / "missing-dir")  # the model is gone (or never came)
    e = w.restart()
    try:
        for f in (lambda: e.make_collection(A, "other"), lambda: e.submit(A, "notes", [doc("a", "x")]),
                  lambda: e.query(A, "notes", "x")):
            with pytest.raises(E.ModelUnavailable) as ei:
                f()
            assert "missing-dir" in str(ei.value) and "not installed" in str(ei.value)
        assert e.list_collections(A) == ["notes"]  # the rest still works
        assert e.index_state(A, "notes")["read"] == 4
        assert w.models.describe()["current"] == ""
        e.remove_collection(A, "notes")
    finally:
        e.stop()


# ---------------------------------------------------------------- apps and storage (FR-013, FR-017)
def test_removed_app_takes_its_collections_or_leaves_them_unreadable(w):
    fill(w)
    w.engine.share(A, "notes", B)
    w.engine.make_collection("org.example.Gamma", "g")
    assert w.engine.app_removed(A, keep=True) == 1
    with pytest.raises(E.UnknownCollection):
        w.engine.query(B, f"{A}:notes", "garden")  # unreadable while the app is away
    assert w.engine.list_all()[0]["kept"] is True
    assert w.engine.list_shared(B) == []
    assert w.engine.query(A, "notes", "garden")[0]  # the app comes back
    assert w.engine.query(B, f"{A}:notes", "garden")[0]
    assert w.engine.app_removed(A, keep=False) == 1
    assert w.engine.list_collections(A) == [] and not (w.root / "apps" / A).exists()
    assert [c["app"] for c in w.engine.list_all()] == ["org.example.Gamma"]


def test_a_collection_can_live_in_the_owners_own_folder(w):
    (w.data / A).mkdir()
    e = w.engine
    e.make_collection(A, "journal", "search/journal")
    e.submit(A, "journal", [doc("x", "the garden")])
    w.drain()
    inside = w.data / A / "search" / "journal" / "search-journal" / "collection.db"
    assert inside.is_file() and not (w.root / "apps").exists() or not list((w.root / "apps").rglob("collection.db"))
    assert e.query(A, "journal", "garden")[0]
    for bad in ("../x", "/etc", "a/../../b"):
        with pytest.raises(E.InvalidArgument):
            e.make_collection(A, f"c{abs(hash(bad))}", bad)
    (w.data / A / "link").symlink_to(w.root)  # a link out of the folder
    with pytest.raises(E.InvalidArgument):
        e.make_collection(A, "esc", "link")
    with pytest.raises(E.InvalidArgument):
        e.make_collection(B, "nofolder", "x")  # B has no data folder
    e.remove_collection(A, "journal")
    assert not inside.exists()


def test_a_location_cannot_be_made_to_point_at_another_apps_collection(w):
    """An owner-chosen folder is the owner's own: a link in it must not lead to another app's data."""
    fill(w, app=B, name="private")  # B's collection lives under the service's own folder
    victim = w.root / "apps" / B / "private"
    assert (victim / "collection.db").is_file()
    (w.data / A / "search").mkdir(parents=True)
    e = w.engine
    # a link placed before the collection is made
    (w.data / A / "search" / "search-notes").symlink_to(victim)
    with pytest.raises(E.InvalidArgument):
        e.make_collection(A, "notes", "search")
    assert e.list_collections(A) == []
    # a link swapped in afterwards (the folder replaced by one that leads out)
    e.make_collection(A, "journal", "search")
    e.submit(A, "journal", [doc("mine", "the garden")])
    w.drain()
    real = w.data / A / "search" / "search-journal"
    real.rename(w.data / A / "moved")
    real.symlink_to(victim)
    e2 = w.restart()
    with pytest.raises(E.InvalidArgument):
        e2.query(A, "journal", "garden")
    assert e2.query(B, "private", "garden")[0]  # the victim is untouched and still answers its owner
    e2.admin_delete(A, "journal")
    assert (victim / "collection.db").is_file()  # deleting the entry did not follow the link
    assert [r["name"] for r in e2.list_all()] == ["private"]
    # the same with the folder above the collection swapped for a link
    e2.make_collection(A, "diary", "search")
    (w.data / A / "search" / "search-diary").rename(w.data / A / "kept-diary")
    (w.data / A / "search").rename(w.data / A / "search-old")
    (w.data / A / "search").symlink_to(w.root / "apps")
    w.restart()
    with pytest.raises(E.InvalidArgument):
        w.engine.query(A, "diary", "x")
    assert w.engine.list_collections(A) == ["diary"]  # still listed (its owner may delete it)


def test_settings_view_lists_sizes_and_deletes(w):
    fill(w)
    w.engine.share(A, "notes", B)
    (row,) = w.engine.list_all()
    assert (row["app"], row["name"], row["documents"], row["shared_with"]) == (A, "notes", 4, [B])
    assert row["bytes"] > 4 * 100
    w.engine.admin_delete(A, "notes")
    assert w.engine.list_all() == []
    assert w.engine.list_shared(B) == []


# ---------------------------------------------------------------- long texts and parts (Edge cases)
def test_split_parts():
    assert split_parts("short", 100) == ["short"]
    text = " ".join(f"word{i}" for i in range(500))
    parts = split_parts(text, 200)
    assert len(parts) > 10 and all(len(p) <= 200 for p in parts)
    assert " ".join(parts).split() == text.split()  # nothing lost


def test_a_very_long_text_is_found_by_what_it_says_late(w):
    long_text = ("the kitchen and the window " * 40) + "and finally the bicycle " + ("more bread " * 40)
    fill(w, docs=[doc("long", long_text), doc("other", "mountain and music")])
    assert w.engine.query(A, "notes", "bicycle", 1)[0][0][0] == "long"
    assert w.models.get("standin-1").max_chars < len(long_text)


def test_stopping_refuses_with_a_reason(w):
    w.engine._stopping = True
    with pytest.raises(E.ServiceStopped):
        w.engine.query(A, "x", "y")
    w.engine._stopping = False


# ---------------------------------------------------------------- 10,000 documents (FR-007, FR-041, FR-042)
@pytest.mark.skipif(not os.environ.get("GLASSINE_SEARCH_PERF"),
                    reason="timing test: GLASSINE_SEARCH_PERF=1 (make check-perf)")
def test_a_collection_of_ten_thousand_documents_answers_fast_and_is_small(tmp_path):
    import time

    from glassine_search.model import Embedder

    class Wide(Embedder):
        id, dims = "wide", 384

        def embed(self, texts, kind):
            return np.tile(np.ones(384, np.float32) / np.sqrt(384), (len(texts), 1))

    ms = ModelStore(tmp_path / "none")
    ms.register(Wide(), 1)
    w = World(tmp_path, models=ms)
    try:
        w.engine.make_collection(A, "big")
        st = w.engine._store(A, "big")
        rng = np.random.default_rng(0)
        for i in range(10_000):
            v = rng.normal(size=384).astype(np.float32)
            st.put(f"id-{i}", "en", {"n": i}, "f" * 32, {"wide": v / np.linalg.norm(v)})
        st.set("active_model", "wide")
        t = time.time()
        res, state = w.engine.query(A, "big", "anything", 10, {"n": {"gte": 100}})
        assert time.time() - t < 3.0 and len(res) == 10 and state["read"] == 10_000  # no index structure built
        t = time.time()
        w.engine.query(A, "big", "anything again", 10)
        assert time.time() - t < 0.5
        size = (st.dir / "collection.db").stat().st_size
        assert size < 1500 * 10_000  # about a kilobyte per document at 384 dimensions
    finally:
        w.engine.stop()


def test_maintenance_before_exit_reclaims_removed_documents(w):
    fill(w, docs=[doc("zz-removed-id-77", "the garden"), doc("zz-kept-id-88", "a train")])
    w.engine.remove_documents(A, "notes", ["zz-removed-id-77"])
    st = w.engine._store(A, "notes")
    assert st.get("dirty") == "1"
    w.engine.maintenance(only_dirty=True)
    assert st.get("dirty") is None
    blob = all_bytes(w.root)
    assert b"zz-removed-id-77" not in blob and b"zz-kept-id-88" in blob
