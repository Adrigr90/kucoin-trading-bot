"""What the states of the uploads of the two installations say, every hour and without network
(02 §7.11.5, F5K1C-08).

KuCoin's installed upload admits nothing over the 19 GB, but when it has nothing to send it only
writes what the bucket holds: its cycle ends without errors. So this looks at what the last
listing of each one saw. It also looks at the age of the last recoverable point of this
installation, which a deferred upload does not move."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from kbot.core.instancia import INSTANCE, Instance
from kbot.upload import state, turno
from kbot.upload.service import BUDGET_BYTES

OLDEST_POINT = timedelta(hours=13)  # one upload every six hours, and one lost (02 §7.11.5)


def problems(
    now: datetime,
    ours: Instance = INSTANCE,
    others: Sequence[Instance] = (turno.OTHER,),
    oldest: timedelta = OLDEST_POINT,
) -> list[str]:
    found = []
    for who in (*others, ours):
        path = who.data / "subidas" / state.STATE
        known = state.load(path)
        if known is None:
            found.append(f"{who.name}: {path} cannot be read")
            continue
        used = known.get("ocupado")
        if type(used) is not int:
            found.append(f"{who.name}: it does not say what the bucket holds")
        elif used > BUDGET_BYTES:
            found.append(f"{who.name}: the bucket held {used} bytes, over {BUDGET_BYTES}")
        if who is ours:
            found += _age(known.get("ultima_subida_completa"), now, who, oldest)
    return found


def _age(point: object, now: datetime, who: Instance, oldest: timedelta) -> list[str]:
    try:
        age = now - datetime.fromisoformat(str(point))
    except (TypeError, ValueError):
        return [f"{who.name}: there is no recoverable point in the bucket"]
    if age > oldest:
        return [f"{who.name}: its last recoverable point is {age} old, over {oldest}"]
    return []
