#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Measure small multilingual embedding models for the system search service (FR-020).

Public data only (nothing is committed; both are downloaded into --cache):
  * XQuAD (Google DeepMind, CC BY-SA 4.0): the same 240 paragraphs and 1190 questions in
    English and German (https://github.com/google-deepmind/xquad).
Public models only, each under MIT or Apache-2.0, fetched at a pinned revision.

Tasks (MRR@10 unless noted; one right document per question):
  * A. paragraphs, one language per corpus: en->en, de->de (240 paragraphs each), and the
    cross-language en->de (English question, German paragraphs only) and de->en.
  * B. paragraphs, one MIXED corpus: the even paragraphs in English, the odd ones in German
    (240 documents, each exists in one language only), asked with all 1190 questions in both
    languages (2380 queries): the way a person's journal is mixed. Reported overall and for
    the cross-language part (question language != document language).
  * C. the same mixed corpus at sentence level (about 1500 short documents; the right one is
    the sentence holding the answer): short entries, overall and cross-language.
  * D. short text, translation matching: the 1190 English questions against the 1190 German
    ones and back: recall@1.
  "quality" = mean of A (4 numbers), B and C, reported for reference. THE DECISION RULE (fixed
  before the choice): the spec's collections hold both languages, so the model with the best
  "mixed" score (mean of B and C) wins; within 0.01 the cheaper one (CPU per document, runtime
  needs) decides. A model that is best only where the corpus is one language (A) does not.
Cost, on the host CPU only:
  * size on disk of what would ship (transformers: dynamic int8 ONNX; static models:
    per-row int8 table + scales), reported with the tokenizer.
  * time to embed one paragraph (median), one query (median), and a query against 10,000
    documents (embed + brute-force top-10 over 10,000 stored vectors), with --threads
    intra-op threads.

Usage:
  python tools/measure-embedding-models.py --cache DIR [--threads 2] [--models a,b] [--json out.json]
Needs: numpy, onnxruntime, tokenizers (and onnx for the int8 conversion).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import struct
import sys
import time
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from glassine_search.engine import split_parts  # noqa: E402  the service's own way of reading long text

XQUAD = "https://raw.githubusercontent.com/google-deepmind/xquad/{rev}/xquad.{lang}.json"
XQUAD_REV = "7d30520c717524000f0d9d2f9c10a069acd9d285"  # pinned commit of google-deepmind/xquad
HF = "https://huggingface.co/{id}/resolve/{rev}/{path}"

# id, pinned revision, licence, kind, recipe. Prefixes and pooling follow each model card
# (e5 needs "query: " / "passage: "; the MiniLM paraphrase model uses mean pooling).
MODELS = {
    "multilingual-e5-small": dict(
        id="intfloat/multilingual-e5-small", rev="614241f622f53c4eeff9890bdc4f31cfecc418b3",
        license="MIT", kind="onnx", onnx="onnx/model.onnx", tokenizer="tokenizer.json",
        pooling="mean", q_prefix="query: ", d_prefix="passage: ", max_length=512),
    "paraphrase-multilingual-MiniLM-L12-v2": dict(
        id="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        rev="e8f8c211226b894fcb81acc59f3b34ba3efd5f42", license="Apache-2.0", kind="onnx",
        onnx="onnx/model.onnx", tokenizer="tokenizer.json", pooling="mean",
        q_prefix="", d_prefix="", max_length=128),
    # the same model read the way the service reads it: documents longer than part_chars are cut
    # into parts, each embedded, the vector is the mean of the parts (spec 001, Edge cases)
    "paraphrase-multilingual-MiniLM-L12-v2+parts": dict(
        id="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        rev="e8f8c211226b894fcb81acc59f3b34ba3efd5f42", license="Apache-2.0", kind="onnx",
        onnx="onnx/model.onnx", tokenizer="tokenizer.json", pooling="mean",
        q_prefix="", d_prefix="", max_length=128, part_chars=400),
    "potion-multilingual-128M": dict(
        id="minishlab/potion-multilingual-128M", rev="73908c3438cf03b6a01bcb9611d62b23d0726f08",
        license="MIT", kind="static", weights="model.safetensors", tokenizer="tokenizer.json",
        q_prefix="", d_prefix=""),
    "static-similarity-mrl-multilingual-v1": dict(
        id="sentence-transformers/static-similarity-mrl-multilingual-v1",
        rev="b68f4122911bcffcd6e1f695f2d99cd6788972d8", license="Apache-2.0", kind="static",
        weights="0_StaticEmbedding/model.safetensors",
        tokenizer="0_StaticEmbedding/tokenizer.json", q_prefix="", d_prefix=""),
    "static-similarity-mrl-multilingual-v1@512": dict(
        id="sentence-transformers/static-similarity-mrl-multilingual-v1",
        rev="b68f4122911bcffcd6e1f695f2d99cd6788972d8", license="Apache-2.0", kind="static", dims=512,
        weights="0_StaticEmbedding/model.safetensors",
        tokenizer="0_StaticEmbedding/tokenizer.json", q_prefix="", d_prefix=""),
    "static-similarity-mrl-multilingual-v1@256": dict(
        id="sentence-transformers/static-similarity-mrl-multilingual-v1",
        rev="b68f4122911bcffcd6e1f695f2d99cd6788972d8", license="Apache-2.0", kind="static", dims=256,
        weights="0_StaticEmbedding/model.safetensors",
        tokenizer="0_StaticEmbedding/tokenizer.json", q_prefix="", d_prefix=""),
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch(url: str, dest: Path) -> Path:
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "glassine-search-measure"})
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
        for b in iter(lambda: r.read(1 << 20), b""):
            f.write(b)
    tmp.rename(dest)
    return dest


# ---------------------------------------------------------------- data

def load_xquad(cache: Path):
    """-> {lang: {'paras': [str], 'questions': [(text, para_index)]}} aligned across languages."""
    out = {}
    for lang in ("en", "de"):
        p = fetch(XQUAD.format(rev=XQUAD_REV, lang=lang), cache / f"xquad.{lang}.json")
        paras, qs, starts = [], [], {}
        for art in json.loads(p.read_text(encoding="utf-8"))["data"]:
            for para in art["paragraphs"]:
                pi = len(paras)
                paras.append(para["context"])
                for qa in para["qas"]:
                    qs.append((qa["question"], pi, qa["id"]))
                    starts[qa["id"]] = qa["answers"][0]["answer_start"]
        out[lang] = {"paras": paras, "questions": qs, "answer_starts": starts}
    # the two files list the same paragraphs/questions in the same order
    assert len(out["en"]["paras"]) == len(out["de"]["paras"])
    assert [q[2] for q in out["en"]["questions"]] == [q[2] for q in out["de"]["questions"]]
    return out


# ---------------------------------------------------------------- models

def load_safetensors(path: Path) -> dict[str, np.ndarray]:
    raw = path.read_bytes()
    (n,) = struct.unpack("<Q", raw[:8])
    header = json.loads(raw[8:8 + n])
    dt = {"F32": np.float32, "F16": np.float16}
    res = {}
    for k, v in header.items():
        if k == "__metadata__":
            continue
        a, b = v["data_offsets"]
        res[k] = np.frombuffer(raw[8 + n + a:8 + n + b], dtype=dt[v["dtype"]]).reshape(v["shape"])
    return res


def normalize(x: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(x, axis=-1, keepdims=True)
    return x / np.maximum(n, 1e-12)


class OnnxModel:
    def __init__(self, spec, mdir: Path, threads: int, quant: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        o = ort.SessionOptions()
        o.intra_op_num_threads = threads
        o.inter_op_num_threads = 1
        o.log_severity_level = 3
        self.sess = ort.InferenceSession(str(quant), o, providers=["CPUExecutionProvider"])
        self.names = {i.name for i in self.sess.get_inputs()}
        self.tok = Tokenizer.from_file(str(mdir / spec["tokenizer"]))
        self.tok.enable_truncation(spec["max_length"])
        self.tok.enable_padding()
        self.spec = spec

    def embed(self, texts, kind, batch=16):
        pc = self.spec.get("part_chars")
        if pc and kind == "document" and any(len(t) > pc for t in texts):
            parts, owner = [], []
            for i, t in enumerate(texts):
                for p in split_parts(t, pc):
                    parts.append(p)
                    owner.append(i)
            v = self._embed(parts, kind, batch)
            owner = np.array(owner)
            return normalize(np.stack([v[owner == i].mean(0) for i in range(len(texts))]))
        return self._embed(texts, kind, batch)

    def _embed(self, texts, kind, batch=16):
        pre = self.spec["q_prefix"] if kind == "query" else self.spec["d_prefix"]
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out = [None] * len(texts)
        for s in range(0, len(order), batch):
            idx = order[s:s + batch]
            enc = self.tok.encode_batch([pre + texts[i] for i in idx])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.names:
                feed["token_type_ids"] = np.zeros_like(ids)
            h = self.sess.run(None, feed)[0].astype(np.float32)
            m = mask[:, :, None].astype(np.float32)
            v = normalize((h * m).sum(1) / np.maximum(m.sum(1), 1))
            for i, row in zip(idx, v):
                out[i] = row
        return np.stack(out)


class StaticModel:
    def __init__(self, spec, mdir: Path):
        from tokenizers import Tokenizer
        w = load_safetensors(mdir / spec["weights"])
        table = next(iter(w.values())).astype(np.float32)
        if spec.get("dims"):  # Matryoshka: the first dims columns are a model of their own
            table = table[:, :spec["dims"]]
        # what would ship: per-row int8 + one float32 scale per row
        scale = np.maximum(np.abs(table).max(1), 1e-9) / 127.0
        self.q = np.round(table / scale[:, None]).astype(np.int8)
        self.scale = scale.astype(np.float32)
        self.tok = Tokenizer.from_file(str(mdir / spec["tokenizer"]))
        self.tok.no_padding()
        self.tok.no_truncation()
        self.dims = table.shape[1]
        self.shipped_bytes = self.q.nbytes + self.scale.nbytes

    def embed(self, texts, kind, batch=0):
        out = np.zeros((len(texts), self.dims), np.float32)
        for i, e in enumerate(self.tok.encode_batch(texts, add_special_tokens=False)):
            if e.ids:
                rows = self.q[e.ids].astype(np.float32) * self.scale[e.ids][:, None]
                out[i] = rows.mean(0)
        return normalize(out)


def prepare_onnx(spec, mdir: Path) -> Path:
    """The dynamic int8 ONNX (the repo's recipe for its other model): what would ship."""
    q = mdir / "model.int8.onnx"
    if not q.exists():
        from onnxruntime.quantization import QuantType, quantize_dynamic
        quantize_dynamic(str(mdir / spec["onnx"]), str(q), weight_type=QuantType.QInt8)
    return q


def get_model(name: str, spec: dict, cache: Path, threads: int):
    mdir = cache / "models" / name.split("@")[0]
    files = [spec["tokenizer"]] + ([spec["onnx"]] if spec["kind"] == "onnx" else [spec["weights"]])
    pins = {}
    for f in files:
        p = fetch(HF.format(id=spec["id"], rev=spec["rev"], path=f), mdir / f)
        pins[f] = sha256(p)
    if spec["kind"] == "onnx":
        q = prepare_onnx(spec, mdir)
        model = OnnxModel(spec, mdir, threads, q)
        size = q.stat().st_size + (mdir / spec["tokenizer"]).stat().st_size
        dims = model.sess.get_outputs()[0].shape[-1]
    else:
        model = StaticModel(spec, mdir)
        size = model.shipped_bytes + (mdir / spec["tokenizer"]).stat().st_size
        dims = model.dims
    return model, size, dims, pins


# ---------------------------------------------------------------- metrics

def rank_list(scores: np.ndarray, gold: list[int]) -> list[int]:
    return [int((scores[i] > scores[i, g]).sum()) + 1 for i, g in enumerate(gold)]


def mrr_of(ranks: list[int]) -> dict:
    n = len(ranks)
    return dict(mrr10=round(sum(1.0 / r for r in ranks if r <= 10) / n, 4),
                r1=round(sum(r == 1 for r in ranks) / n, 4), r5=round(sum(r <= 5 for r in ranks) / n, 4))


def rank_metrics(scores: np.ndarray, gold: list[int]):
    """scores (n_queries, n_docs); gold[i] = the one right doc. -> MRR@10, R@1, R@5."""
    mrr = r1 = r5 = 0.0
    for i, g in enumerate(gold):
        rank = int((scores[i] > scores[i, g]).sum()) + 1
        r1 += rank == 1
        r5 += rank <= 5
        mrr += 1.0 / rank if rank <= 10 else 0.0
    n = len(gold)
    return dict(mrr10=round(mrr / n, 4), r1=round(r1 / n, 4), r5=round(r5 / n, 4))


SENT = re.compile(r"(?<=[.!?])\s+(?=[\"\u201e\u201c(\[A-Z\u00c4\u00d6\u00dc0-9])")


def sentences_with_answer(context: str, start: int):
    """-> (list of sentences, index of the one holding character `start`)."""
    spans, pos = [], 0
    for m in SENT.finditer(context):
        spans.append((pos, m.start()))
        pos = m.end()
    spans.append((pos, len(context)))
    idx = next((i for i, (a, b) in enumerate(spans) if a <= start < b), len(spans) - 1)
    return [context[a:b] for a, b in spans], idx


def quality(model, data):
    n = len(data["en"]["paras"])
    emb = {lang: model.embed(data[lang]["paras"], "document") for lang in ("en", "de")}
    res = {}
    # A: one language per corpus
    for qlang in ("en", "de"):
        qv = model.embed([q[0] for q in data[qlang]["questions"]], "query")
        for dlang in ("en", "de"):
            res[f"A {qlang}->{dlang}"] = rank_metrics(qv @ emb[dlang].T, [q[1] for q in data[qlang]["questions"]])
    # B: mixed corpus, even paragraphs in en, odd in de
    lang_of = ["en" if i % 2 == 0 else "de" for i in range(n)]
    mixed = np.stack([emb[lang_of[i]][i] for i in range(n)])
    qs = {l: model.embed([q[0] for q in data[l]["questions"]], "query") for l in ("en", "de")}
    allq = np.concatenate([qs["en"], qs["de"]])
    gold = [q[1] for l in ("en", "de") for q in data[l]["questions"]]
    qlangs = [l for l in ("en", "de") for _ in data[l]["questions"]]
    ranks = rank_list(allq @ mixed.T, gold)
    res["B mixed"] = mrr_of(ranks)
    res["B mixed cross"] = mrr_of([r for r, ql, g in zip(ranks, qlangs, gold) if ql != lang_of[g]])
    # C: the same at sentence level
    sents, owner = {l: [] for l in ("en", "de")}, {l: [] for l in ("en", "de")}
    gold_c = {l: [] for l in ("en", "de")}
    for l in ("en", "de"):
        for i, para in enumerate(data[l]["paras"]):
            ss, _ = sentences_with_answer(para, 0)
            sents[l].append(ss)
    docs, doc_lang = [], []
    first = {}
    for i in range(n):
        l = lang_of[i]
        first[i] = len(docs)
        docs.extend(sents[l][i])
        doc_lang.extend([l] * len(sents[l][i]))
    dv = model.embed(docs, "document")
    qgold, qlang_c = [], []
    for ql in ("en", "de"):
        for q in data[ql]["questions"]:
            qid, pi = q[2], q[1]
            dl = lang_of[pi]
            start = data[dl]["answer_starts"][qid]
            ss, idx = sentences_with_answer(data[dl]["paras"][pi], start)
            qgold.append(first[pi] + idx)
            qlang_c.append(ql)
    ranks = rank_list(allq @ dv.T, qgold)
    res["C sentences"] = mrr_of(ranks)
    res["C sentences cross"] = mrr_of([r for r, ql, g in zip(ranks, qlang_c, qgold) if ql != doc_lang[g]])
    # D: short text, translation matching of the questions
    qe = model.embed([q[0] for q in data["en"]["questions"]], "document")
    qd = model.embed([q[0] for q in data["de"]["questions"]], "document")
    s = qe @ qd.T
    g = list(range(len(qe)))
    res["D en->de r1"] = rank_metrics(s, g)["r1"]
    res["D de->en r1"] = rank_metrics(s.T.copy(), g)["r1"]
    a4 = [res[f"A {x}"]["mrr10"] for x in ("en->en", "de->de", "en->de", "de->en")]
    res["quality"] = round(statistics.mean(a4 + [res["B mixed"]["mrr10"], res["C sentences"]["mrr10"]]), 4)
    res["cross_quality"] = round(statistics.mean([res["A en->de"]["mrr10"], res["A de->en"]["mrr10"],
                                                  res["B mixed cross"]["mrr10"], res["C sentences cross"]["mrr10"]]), 4)
    res["mixed"] = round((res["B mixed"]["mrr10"] + res["C sentences"]["mrr10"]) / 2, 4)
    res["short_r1"] = round((res["D en->de r1"] + res["D de->en r1"]) / 2, 4)
    return res


def timing(model, data, dims):
    paras = data["en"]["paras"] + data["de"]["paras"]
    qs = [q[0] for q in data["en"]["questions"]][:60]
    model.embed(paras[:4], "document")  # warm up
    def med(f, reps):
        ts = []
        for _ in range(reps):
            t = time.perf_counter()
            f()
            ts.append((time.perf_counter() - t) * 1000)
        return round(statistics.median(ts), 1)
    i = iter(range(10**9))
    para_ms = med(lambda: model.embed([paras[next(i) % len(paras)]], "document"), 30)
    q_ms = med(lambda: model.embed([qs[next(i) % len(qs)]], "query"), 40)
    rng = np.random.default_rng(1)
    mat = normalize(rng.normal(size=(10000, dims)).astype(np.float32))
    qv = model.embed([qs[0]], "query")[0]

    def top():
        s = mat @ qv
        np.argpartition(-s, 10)[:10]
    scan_ms = med(top, 40)
    return dict(paragraph_ms=para_ms, query_ms=q_ms, scan10k_ms=scan_ms,
                query_10k_ms=round(q_ms + scan_ms, 1),
                avg_paragraph_chars=int(statistics.mean(len(p) for p in paras)))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cache", required=True, type=Path)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--models", default=",".join(MODELS))
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    a.cache.mkdir(parents=True, exist_ok=True)
    data = load_xquad(a.cache)
    results = {}
    for name in a.models.split(","):
        spec = MODELS[name]
        print(f"== {name} ({spec['license']})", file=sys.stderr)
        model, size, dims, pins = get_model(name, spec, a.cache, a.threads)
        r = dict(id=spec["id"], revision=spec["rev"], license=spec["license"], dims=dims,
                 shipped_mb=round(size / 1e6, 1), source_sha256=pins,
                 quality=quality(model, data), timing=timing(model, data, dims),
                 threads=a.threads)
        results[name] = r
        print(json.dumps(r, indent=1), file=sys.stderr)
        del model
    if a.json:
        a.json.write_text(json.dumps(results, indent=1))
    hdr = ("model", "MB", "dims", "mixed(B,C)", "quality(ref)", "cross", "en>en", "de>de", "en>de", "de>en", "B mixed",
           "C sent", "D r1", "para ms", "q ms", "q@10k ms")
    print("| " + " | ".join(hdr) + " |")
    print("|" + "---|" * len(hdr))
    for name, r in results.items():
        q, t = r["quality"], r["timing"]
        print("| " + " | ".join(str(x) for x in (
            name, r["shipped_mb"], r["dims"], q["mixed"], q["quality"], q["cross_quality"],
            q["A en->en"]["mrr10"], q["A de->de"]["mrr10"], q["A en->de"]["mrr10"], q["A de->en"]["mrr10"],
            q["B mixed"]["mrr10"], q["C sentences"]["mrr10"], q["short_r1"],
            t["paragraph_ms"], t["query_ms"], t["query_10k_ms"])) + " |")


if __name__ == "__main__":
    main()
