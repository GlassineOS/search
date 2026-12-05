# SPDX-License-Identifier: GPL-2.0-or-later
"""Failure reasons (FR-031). Each has a stable D-Bus error name org.glassine.Search1.Error.<Code>."""
from __future__ import annotations

ERROR_PREFIX = "org.glassine.Search1.Error."


class SearchError(Exception):
    """A failure the caller is told about, with a plain reason. Never carries document text."""
    code = "Failed"

    def __init__(self, message: str = ""):
        super().__init__(message or self.__class__.__doc__ or self.code)

    @property
    def dbus_name(self) -> str:
        return ERROR_PREFIX + self.code


def _err(code: str, doc: str):
    return type(code, (SearchError,), {"code": code, "__doc__": doc})


UnknownCollection = _err("UnknownCollection", "no such collection (for this caller)")
NotYours = _err("NotYours", "the collection is shared with you for reading only")
OverQuota = _err("OverQuota", "over the app's quota")
TextTooLarge = _err("TextTooLarge", "text, metadata or batch too large")
InvalidArgument = _err("InvalidArgument", "invalid argument")
ModelUnavailable = _err("ModelUnavailable", "the search model is not installed")
ServiceStopped = _err("ServiceStopped", "the service is stopping")
UnknownCaller = _err("UnknownCaller", "the service does not know this caller")
StorageFull = _err("StorageFull", "storage is full; nothing was accepted")
NotAllowed = _err("NotAllowed", "this caller may not do that")
