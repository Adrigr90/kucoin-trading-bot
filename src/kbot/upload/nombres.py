"""The names of the objects of the bucket (02 §13.1, point 4, E4c-2; §7.11.2). Each copy is two:
its dump and its manifest, under the prefix of its installation."""

from __future__ import annotations

from kbot.backup import local
from kbot.core.instancia import INSTANCE

FOLDERS = {
    local.HOT_PREFIX: "caliente",
    local.DAY_PREFIX: "dia",
    local.GLOBALS_PREFIX: "globales",
    local.PREVIA_PREFIX: "previa",
}


def objects_of(copy: str, installation: str | None = None) -> tuple[str, str]:
    """The two objects of a copy in the bucket, its dump and its manifest, under the prefix of
    this installation or of another one."""
    installation = INSTANCE.prefix if installation is None else installation
    prefix = next(p for p in FOLDERS if copy.startswith(p))
    folder = f"{installation}{FOLDERS[prefix]}/{copy}"
    return f"{folder}/{local.DUMP}", f"{folder}/{local.MANIFEST}"


def copy_of(name: str) -> str | None:
    """The copy of this installation an object of the bucket belongs to, or None for
    anything else, such as an object of another one (KI3)."""
    if not name.startswith(INSTANCE.prefix):
        return None
    parts = name.removeprefix(INSTANCE.prefix).split("/")
    if len(parts) != 3 or parts[2] not in (local.DUMP, local.MANIFEST):
        return None
    prefix = next((p for p, folder in FOLDERS.items() if folder == parts[0]), None)
    if prefix is None or not parts[1].startswith(prefix):
        return None
    return parts[1]
