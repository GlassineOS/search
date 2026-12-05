# SPDX-License-Identifier: GPL-2.0-or-later
"""The system semantic search service (specs/001-semantic-search-service/spec.md).

One on-demand session-bus service that turns apps' documents into vectors and compares
them. It keeps vectors, ids, metadata and a fingerprint per document, never the text.
"""

INTERFACE_VERSION = 1
BUS_NAME = "org.glassine.Search1"
OBJECT_PATH = "/org/glassine/Search1"
IFACE = "org.glassine.Search1"
ADMIN_IFACE = "org.glassine.Search1.Admin"
CLIENT_IFACE = "org.glassine.Search1.Client"
