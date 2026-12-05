# SPDX-License-Identifier: GPL-2.0-or-later
"""Who is calling (FR-032): the system's answer, never the caller's.

The bus daemon tells the service the process id and user id behind a connection. A resolver
turns that into an app id, from what the session records about an app (GlassineOS/docs
decision 0019):

- a Flatpak sandbox: ``/proc/<pid>/root/.flatpak-info``;
- else the app's own control group, the last name of the process's cgroup path:
  ``app-<launcher>-<App.Id>-<n>.scope``. On GlassineOS the launch helper starts every app in
  such a group (``app-glassine-...``), and the background manager keeps the name wherever it
  moves the process (``/glassine-bg/app-...scope``, ``/glassine-bg/frozen/app-...scope``).
  systemd's launchers use the same form (also as ``...@<n>.service``), so one rule serves
  both. A ``-`` inside an id is written ``\x2d`` there.

Only a reverse-DNS id counts. A process in neither has no app id and is refused
(UnknownCaller): nobody else may list, count or query a collection. The group name is a
convention between the launcher and the services, not a boundary: only a sandbox keeps one
app from starting as another.
"""
from __future__ import annotations

import configparser
import re
from pathlib import Path



_ESCAPED = re.compile(r"\\x([0-9A-Fa-f]{2})")
_APP_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)+$")


def app_id_from_cgroup(text: str) -> str | None:
    for line in text.splitlines():
        unit = line.rsplit("/", 1)[-1]
        if not unit.startswith("app-"):
            continue
        stem = re.sub(r"\.(scope|service)$", "", unit)
        stem = re.sub(r"@[^-]*", "", stem)
        # the parts first, their escapes after: an id's own "-" (\x2d) is not a separator
        for part in stem.split("-")[1:]:  # drop "app"
            tok = _ESCAPED.sub(lambda m: chr(int(m.group(1), 16)), part)
            if _APP_ID.match(tok):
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
