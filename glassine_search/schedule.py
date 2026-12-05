# SPDX-License-Identifier: GPL-2.0-or-later
"""When waiting documents may be read (FR-021)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from .errors import InvalidArgument

DEFAULT_SCHEDULE = "idle-or-charging"
_AT = re.compile(r"^at:([01]\d|2[0-3]):([0-5]\d)$")
KINDS = ("idle", "charging", "idle-or-charging", "now")


@dataclass(frozen=True)
class PowerState:
    idle: bool = False
    charging: bool = False
    battery_low: bool = False


def validate(s: str) -> str:
    if s in KINDS or _AT.match(s):
        return s
    raise InvalidArgument("schedule must be one of idle, charging, idle-or-charging, now, at:HH:MM")


def eligible(schedule: str, power: PowerState, now: datetime) -> bool:
    """May documents with this schedule be read now?

    A low battery pauses everything unless the device is charging (also "now"). "now" is
    the owner's urgent mark and ignores idleness; every other schedule needs the device
    idle or charging (at:HH:MM: from that time of day, and only then).
    """
    if power.battery_low and not power.charging:
        return False
    if schedule == "now":
        return True
    ok = power.idle or power.charging
    if schedule == "idle":
        return power.idle
    if schedule == "charging":
        return power.charging
    m = _AT.match(schedule)
    if m:
        return ok and (now.hour, now.minute) >= (int(m.group(1)), int(m.group(2)))
    return ok
