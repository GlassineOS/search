# SPDX-License-Identifier: GPL-2.0-or-later
PYTHON ?= python3
NODE ?= node
TMP ?= .cache-local
MODELS ?= .cache/glassine-search/models

.PHONY: check test-py test-js check-browser check-github check-perf models check-models golden

# Offline: synthetic model, sample pages; no network, no model download.
check: test-py test-js

test-py:
	mkdir -p $(TMP)
	$(PYTHON) -m pytest -q --basetemp=$(TMP)/pytest

test-js:
	for f in glassine_docs/web/*.js; do $(NODE) --check $$f || exit 1; done
	$(PYTHON) -I tests/make_parity.py $(TMP)/parity
	GDS_PARITY_DIR=$(TMP)/parity $(NODE) --test tests/js/*.test.js

# Timing tests (10,000 documents): too tight for a loaded package or CI builder, so `check` skips them.
check-perf:
	mkdir -p $(TMP)
	GLASSINE_SEARCH_PERF=1 $(PYTHON) -m pytest -q --basetemp=$(TMP)/pytest tests/test_search_engine.py -k ten_thousand

# Material's search worker swap in headless Chromium (Playwright). Pins nothing itself:
# install the Material range the docs use (pip install -e ".[dev]" does).
check-browser:
	mkdir -p $(TMP)
	GDS_BROWSER=1 $(PYTHON) -m pytest -q --basetemp=$(TMP)/pytest tests/browser

# Other repositories' pages rendered as GitHub renders them (network: github.com).
check-github:
	mkdir -p $(TMP)
	GDS_GITHUB=1 $(PYTHON) -m pytest -q --basetemp=$(TMP)/pytest tests/test_github_render.py

# The real models (downloads them once into $(MODELS); HF=1 allows Hugging Face).
models:
	$(PYTHON) -m glassine_docs.models fetch --cache $(MODELS) $(if $(HF),--hf)

check-models: models
	GDS_MODELS=$(MODELS) $(PYTHON) -m pytest -q --basetemp=$(TMP)/pytest tests/test_real_models.py
	$(PYTHON) -c "import sys; from pathlib import Path; from glassine_docs import models, staticmodel; e = models.load_lock()['models']['static']; Path('$(TMP)').mkdir(exist_ok=True); Path('$(TMP)/static-model.bin').write_bytes(staticmodel.convert(models.model_dir(Path('$(MODELS)'), e), e))"
	$(PYTHON) -I tests/make_parity.py $(TMP)/parity-real $(TMP)/static-model.bin
	GDS_PARITY_DIR=$(TMP)/parity-real $(NODE) --test tests/js/*.test.js

# Regenerate the tokenizer golden fixtures (needs the dev extra: tokenizers).
golden: models
	$(PYTHON) -I tools/make-golden.py $(MODELS)

# The system search service (docs/service.md): the model directory is built from the pinned
# public model (downloads ~470 MB once into $(SEARCH_CACHE), then makes the int8 file with
# onnxruntime) and the recorded en/de set is run against it.
SEARCH_CACHE ?= .cache/glassine-search/hf
SEARCH_MODELS ?= .cache/glassine-search/service-models
.PHONY: search-model check-search-model measure-search-models

search-model:
	$(PYTHON) tools/make-search-model.py --cache $(SEARCH_CACHE) --out $(SEARCH_MODELS)

check-search-model: search-model
	GLASSINE_SEARCH_TEST_MODELS=$(SEARCH_MODELS) $(PYTHON) -m pytest -q -s --basetemp=$(TMP)/pytest tests/test_real_search_model.py

# The measurement behind the model choice (public data, host CPU): prints the table.
measure-search-models:
	$(PYTHON) tools/measure-embedding-models.py --cache .cache/glassine-search/measure --threads 2
