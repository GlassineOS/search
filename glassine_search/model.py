# SPDX-License-Identifier: GPL-2.0-or-later
"""The system's embedding model(s): found at a configurable path, loaded only while work needs it.

Layout of the models directory (installed by the system's updates, never fetched here)::

    <models>/<model id>/model.json      manifest (see MANIFEST FIELDS)
    <models>/<model id>/<files...>

MANIFEST FIELDS: ``id`` (== directory name), ``revision``, ``generation`` (integer, the highest
installed generation is the current model, FR-022), ``license``, ``languages`` (what the model
covers, FR-008), ``type`` ("onnx"), ``dims``, ``files`` ({"model", "tokenizer"}), ``sizes``
({file: bytes}, checked at load), ``pooling`` ("mean" or "cls"), ``query_prefix``,
``document_prefix``, ``max_length``, ``part_chars`` (a longer text is read in parts of about this many characters).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import numpy as np

from .errors import ModelUnavailable

DEFAULT_MODELS_DIR = "/usr/share/glassine/search/models"
ENV_MODELS_DIR = "GLASSINE_SEARCH_MODELS"


def default_models_dir() -> Path:
    return Path(os.environ.get(ENV_MODELS_DIR) or DEFAULT_MODELS_DIR)


def normalize(x: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(x, axis=-1, keepdims=True)
    return (x / np.maximum(n, 1e-12)).astype(np.float32)


class Embedder:
    """Turns texts into unit vectors. kind is "query" or "document"."""
    id: str
    dims: int
    max_chars: int = 2000  # a text longer than this is read in parts (Edge cases)

    def embed(self, texts: list[str], kind: str) -> np.ndarray:  # pragma: no cover
        raise NotImplementedError

    def close(self) -> None:
        pass


class OnnxEmbedder(Embedder):
    """A transformer encoder in ONNX on CPU (dynamic int8), pooled and L2-normalised."""

    def __init__(self, mdir: Path, manifest: dict, threads: int = 2):
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as e:  # pragma: no cover
            raise ModelUnavailable("the search model needs onnxruntime and tokenizers") from e
        self.id = manifest["id"]
        self.dims = int(manifest["dims"])
        self.pooling = manifest.get("pooling", "mean")
        self.max_chars = int(manifest.get("part_chars", self.max_chars))
        self.prefix = {"query": manifest.get("query_prefix", ""),
                       "document": manifest.get("document_prefix", "")}
        files = manifest["files"]
        for name, size in manifest.get("sizes", {}).items():
            if (mdir / name).stat().st_size != size:
                raise ModelUnavailable(f"model file {name} has the wrong size (damaged install?)")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self.session = ort.InferenceSession(str(mdir / files["model"]), opts,
                                            providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.session.get_inputs()}
        self.tok = Tokenizer.from_file(str(mdir / files["tokenizer"]))
        self.tok.enable_truncation(int(manifest.get("max_length", 512)))
        self.tok.enable_padding()

    def embed(self, texts: list[str], kind: str, batch: int = 16) -> np.ndarray:
        pre = self.prefix[kind]
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out: list = [None] * len(texts)
        for s in range(0, len(order), batch):
            idx = order[s:s + batch]
            enc = self.tok.encode_batch([pre + texts[i] for i in idx])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            h = self.session.run(None, feed)[0].astype(np.float32)
            if self.pooling == "cls":
                v = h[:, 0, :]
            else:
                m = mask[:, :, None].astype(np.float32)
                v = (h * m).sum(1) / np.maximum(m.sum(1), 1)
            for i, row in zip(idx, normalize(v)):
                out[i] = row
        return np.stack(out) if out else np.zeros((0, self.dims), np.float32)

    def close(self) -> None:
        pass  # dropped by the store; the memory goes when the last user lets go


def read_manifest(mdir: Path) -> dict:
    m = json.loads((mdir / "model.json").read_text(encoding="utf-8"))
    if m.get("id") != mdir.name:
        raise ValueError("model.json id does not match its directory")
    return m


class ModelStore:
    """Finds models, loads one when work needs it, frees it after an idle time (FR-020)."""

    def __init__(self, path: Path | None = None, *, idle_free_s: float = 60.0, threads: int = 2,
                 clock=time.monotonic):
        self.path = Path(path) if path else default_models_dir()
        self.idle_free_s = idle_free_s
        self.threads = threads
        self.clock = clock
        self._lock = threading.RLock()
        self._loaded: dict[str, tuple[Embedder, float]] = {}
        self._fixed: dict[str, tuple[int, Embedder]] = {}  # embedders handed in (tests, tools)

    def register(self, embedder: Embedder, generation: int = 1) -> None:
        with self._lock:
            self._fixed[embedder.id] = (generation, embedder)

    def manifests(self) -> dict[str, dict]:
        res: dict[str, dict] = {}
        if self.path.is_dir():
            for d in sorted(self.path.iterdir()):
                if (d / "model.json").is_file():
                    try:
                        res[d.name] = read_manifest(d)
                    except (ValueError, OSError):
                        continue
        for mid, (gen, emb) in self._fixed.items():
            res[mid] = {"id": mid, "generation": gen, "dims": emb.dims, "languages": ["en", "de"]}
        return res

    def installed_ids(self) -> list[str]:
        return sorted(self.manifests())

    def current_id(self) -> str | None:
        ms = self.manifests()
        if not ms:
            return None
        return max(ms, key=lambda k: (int(ms[k].get("generation", 0)), k))

    def describe(self) -> dict:
        ms = self.manifests()
        cur = self.current_id()
        return {"path": str(self.path), "current": cur or "", "installed": sorted(ms),
                "languages": ms[cur].get("languages", []) if cur else []}

    def get(self, model_id: str) -> Embedder:
        with self._lock:
            if model_id in self._fixed:
                return self._fixed[model_id][1]
            hit = self._loaded.get(model_id)
            if hit:
                self._loaded[model_id] = (hit[0], self.clock())
                return hit[0]
            mdir = self.path / model_id
            if not (mdir / "model.json").is_file():
                where = f" at {self.path}" if self.path else ""
                raise ModelUnavailable(f"model {model_id!r} is not installed{where}")
            try:
                manifest = read_manifest(mdir)
                if manifest.get("type", "onnx") != "onnx":
                    raise ModelUnavailable(f"model type {manifest.get('type')!r} is not supported")
                emb = OnnxEmbedder(mdir, manifest, self.threads)
            except ModelUnavailable:
                raise
            except Exception as e:
                raise ModelUnavailable(f"model {model_id!r} cannot be loaded: {type(e).__name__}") from e
            self._loaded[model_id] = (emb, self.clock())
            return emb

    def release_idle(self) -> int:
        """Free models not used for idle_free_s. Returns how many were freed."""
        n = 0
        with self._lock:
            now = self.clock()
            for mid, (emb, last) in list(self._loaded.items()):
                if now - last >= self.idle_free_s:
                    emb.close()
                    del self._loaded[mid]
                    n += 1
        return n

    def loaded_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._loaded)
