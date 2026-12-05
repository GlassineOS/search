#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Build the search service's model directory from the pinned public model (never committed).

Downloads the pinned files of ``glassine_search/models.json`` from Hugging Face (checking each
sha256), converts the ONNX file to dynamic int8 (the recipe measured by
tools/measure-embedding-models.py), and writes ``<out>/<id>/`` with ``model.json`` for the
service to find through GLASSINE_SEARCH_MODELS. The weights ship as their own package later;
this is how that package (and a developer) makes the directory.

  python tools/make-search-model.py --cache DIR --out DIR [--verify-only]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

LOCK = Path(__file__).resolve().parent.parent / "glassine_search" / "models.json"
HF = "https://huggingface.co/{id}/resolve/{rev}/{path}"


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch(url: str, dest: Path, want: str) -> None:
    if dest.exists() and sha256(dest) == want:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "glassine-search-model"})
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
        for b in iter(lambda: r.read(1 << 20), b""):
            f.write(b)
    if sha256(tmp) != want:
        tmp.unlink()
        raise SystemExit(f"checksum mismatch for {url}")
    tmp.rename(dest)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--hf", default="", help="base url override (a mirror)")
    a = ap.parse_args()
    lock = json.loads(LOCK.read_text())
    m = lock["model"]
    src = a.cache / m["id"].replace("/", "--") / m["revision"]
    for f in m["source_files"]:
        url = (a.hf.rstrip("/") + "/" + f["path"]) if a.hf else HF.format(id=m["id"], rev=m["revision"], path=f["path"])
        fetch(url, src / f["path"], f["sha256"])
    out = a.out / m["manifest"]["id"]
    out.mkdir(parents=True, exist_ok=True)
    from onnxruntime.quantization import QuantType, quantize_dynamic
    q = out / m["manifest"]["files"]["model"]
    quantize_dynamic(str(src / m["onnx"]), str(q), weight_type=QuantType.QInt8)
    (out / m["manifest"]["files"]["tokenizer"]).write_bytes((src / "tokenizer.json").read_bytes())
    manifest = dict(m["manifest"])
    manifest["sizes"] = {n: (out / n).stat().st_size for n in manifest["files"].values()}
    manifest["sha256"] = {n: sha256(out / n) for n in manifest["files"].values()}
    manifest["source"] = {"id": m["id"], "revision": m["revision"], "license": m["license"]}
    (out / "model.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {out}")
    for n, h in manifest["sha256"].items():
        print(f"  {n} {manifest['sizes'][n]} {h}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
