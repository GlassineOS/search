# SPDX-License-Identifier: GPL-2.0-or-later
"""Who is calling (FR-032): the system's answer, never the caller's.

The bus daemon tells the service the process id and user id behind a connection. A resolver
turns that into an app id. The default recognises what a Linux session records about an app:
a Flatpak sandbox (``/proc/<pid>/root/.flatpak-info``) and the systemd scope or service an
app was started in (``app-<launcher>-<App.Id>-<n>.scope``, the freedesktop convention). A
process outside both has no app id and is refused (UnknownCaller): nobody else may list, count
or query a collection.
Images with their own app model replace the resolver.
"""
from __future__ import annotations

import configparser
import re
from pathlib import Path



def app_id_from_cgroup(text: str) -> str | None:
    for line in text.splitlines():
        unit = line.rsplit("/", 1)[-1].replace("\\x2d", "-")
        if not unit.startswith("app-"):
            continue
        stem = re.sub(r"\.(scope|service)$", "", unit)
        stem = re.sub(r"@[^-]*", "", stem)
        parts = stem.split("-")[1:]  # drop "app"
        for tok in parts:
            if "." in tok and re.match(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", tok):
                return tok
    return None


def app_id_from_flatpak_info(proc: Path, pid: int) -> str | None:
    p = proc / str(pid) / "root" / ".flatpak-info"
    try:
        cp = configparser.ConfigParser(interpolation=None)
        cp.read_string(p.read_text())
        return cp.get("Application", "name", fallback=None)
    except (OSError, configparser.Error):
        return None


class Resolver:
    """Maps a bus connection's credentials to an app id, or None when it cannot place the caller."""

    def resolve(self, sender: str, uid: int, pid: int) -> str | None:  # pragma: no cover
        raise NotImplementedError


class ProcResolver(Resolver):
    def __init__(self, proc: Path = Path("/proc")):
        self.proc = proc

    def resolve(self, sender: str, uid: int, pid: int) -> str | None:
        app = app_id_from_flatpak_info(self.proc, pid)
        if app:
            return app
        try:
            return app_id_from_cgroup((self.proc / str(pid) / "cgroup").read_text())
        except OSError:
            return None
