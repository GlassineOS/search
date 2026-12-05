# SPDX-License-Identifier: GPL-2.0-or-later
"""The limits of the interface (FR-002, FR-005, FR-006). Readable through GetLimits()."""
from __future__ import annotations

import re

LIMITS = {
    "max_id_bytes": 256,
    "max_text_bytes": 100_000,            # one document's text, UTF-8
    "max_batch_documents": 500,
    "max_batch_bytes": 4_000_000,         # texts of one Submit call together
    "max_metadata_fields": 16,
    "max_metadata_key_bytes": 64,
    "max_metadata_string_bytes": 256,
    "max_query_bytes": 8192,
    "max_results": 100,
    "default_results": 10,
    "max_filter_fields": 8,
    "max_collections_per_app": 64,
    "default_quota_documents": 100_000,
    "default_quota_index_bytes": 200 * 1024 * 1024,
}

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
LANG_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$")
FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
