# SPDX-License-Identifier: GPL-2.0-or-later
"""Idle / charging / low battery, as the system tells them (Assumptions; FR-021).

The default provider reads what a Linux session offers: ``/sys/class/power_supply`` for
charging and the battery level, and logind's ``IdleHint`` of the session for idleness. An image
with its own idea of idleness replaces it. ``GLASSINE_SEARCH_POWER`` (comma list of ``idle``,
``charging``, ``low``) overrides everything, for development and for the tests of images.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from .schedule import PowerState

LOW_PERCENT = 15


def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def read_supplies(base: Path = Path("/sys/class/power_supply")) -> tuple[bool, bool]:
    """-> (charging, low). A machine without a battery counts as being on mains."""
    have_battery = False
    on_mains = False
    charging = False
    level = 100
    if base.is_dir():
        for d in base.iterdir():
            kind = _read(d / "type")
            if kind == "Battery":
                have_battery = True
                if _read(d / "status") in ("Charging", "Full"):
                    charging = True
                cap = _read(d / "capacity")
                if cap.isdigit():
                    level = int(cap)
            elif kind in ("Mains", "USB", "USB_C", "USB_PD", "USB_DCP") and _read(d / "online") == "1":
                on_mains = True
    if not have_battery:
        return True, False
    charging = charging or on_mains
    return charging, (level <= LOW_PERCENT and not charging)


def logind_idle() -> bool:
    try:
        from jeepney import DBusAddress, Properties
        from jeepney.io.blocking import open_dbus_connection
        conn = open_dbus_connection(bus="SYSTEM", auth_timeout=1.0)
        try:
            addr = DBusAddress("/org/freedesktop/login1/session/auto", bus_name="org.freedesktop.login1",
                               interface="org.freedesktop.login1.Session")
            reply = conn.send_and_get_reply(Properties(addr).get("IdleHint"), timeout=2.0)
            return bool(reply.body[0][1])
        finally:
            conn.close()
    except Exception:
        return False


class SystemPower:
    def __init__(self, supplies: Path = Path("/sys/class/power_supply"), idle=logind_idle, ttl: float = 15.0):
        self.supplies, self.idle, self.ttl = supplies, idle, ttl
        self._at = -1e9
        self._last = PowerState()

    def __call__(self) -> PowerState:
        env = os.environ.get("GLASSINE_SEARCH_POWER")
        if env is not None:
            f = {x.strip() for x in env.split(",")}
            return PowerState(idle="idle" in f, charging="charging" in f, battery_low="low" in f)
        now = time.monotonic()
        if now - self._at >= self.ttl:
            charging, low = read_supplies(self.supplies)
            self._last = PowerState(idle=self.idle(), charging=charging, battery_low=low)
            self._at = now
        return self._last
