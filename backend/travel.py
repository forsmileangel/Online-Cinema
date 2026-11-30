"""Travel mode: on a shared network (a hotel), only the TV picked for the trip is listed or sent commands.

Other rooms' TVs can carry the same name as this room's, so the pick is by identity (its uuid).
Off, nothing changes. On, every device list keeps that one TV and every command meant for another
TV is refused; with no TV picked the list is empty. tools/travel-mode.py switches it.
"""
from __future__ import annotations

from . import db

MODE = "travel_mode"  # "1" = on
TV = "travel_tv"  # The uuid of the one TV travel mode allows.
SAVED_LAN = "travel_saved_lan_tv"  # lan_tv before travel mode turned it on; put back when it is turned off.


class OtherTv(RuntimeError):
    """A command for a TV travel mode does not allow."""


def enabled() -> bool:
    return db.get_setting(MODE, "") == "1"


def allowed(uuid: str) -> bool:
    """Whether this TV may be listed and sent commands (every TV, while travel mode is off)."""
    if not enabled():
        return True
    tv = db.get_setting(TV, "")
    return bool(tv) and str(uuid) == tv


def visible(devices: list[dict]) -> list[dict]:
    """The devices of a list that may be shown: all of them, or only the travel TV."""
    if not enabled():
        return devices
    return [d for d in devices if allowed(d.get("uuid", ""))]


def check(uuid: str) -> None:
    """Refuse a command for a TV other than the travel TV."""
    if allowed(uuid):
        return
    if not db.get_setting(TV, ""):
        raise OtherTv("旅遊模式已開啟，但還沒指定房間的電視。請用 tools/travel-mode.py on 指定電視")
    raise OtherTv("旅遊模式只能投放到指定的房間電視，這台不是。要換電視請用 tools/travel-mode.py on")
