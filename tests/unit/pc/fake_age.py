"""A stand-in for age and age-keygen, for the tests of tools/pc/restaurar.ps1 without them
(the real ones decrypt the real copies in tests/db/test_externo_e2e.py).

``age:`` before the plain bytes stands for the encryption, as in tests/unit/restore/world.py.
The first argument says which program it is:
- ``age --decrypt -i KEY -o OUT IN``: KEY must be an identity (``AGE-SECRET-KEY-``); IN must
  start with ``age:``; OUT gets the rest. FAKE_AGE_FAIL=1 makes it fail as a wrong key would.
- ``age-keygen -y KEY``: prints the public key of the identity, from its ``# public key:`` line.
Every key it is given is recorded in FAKE_AGE_LOG, to check that it was read in place."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    program, arguments = argv[0], argv[1:]
    key = Path(arguments[arguments.index("-i" if program == "age" else "-y") + 1])
    log = os.environ.get("FAKE_AGE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(f"{key}\n")
    text = key.read_text(encoding="utf-8")
    if "AGE-SECRET-KEY-" not in text:
        print(f"age: error: {key} is not an identity", file=sys.stderr)
        return 1
    if program == "age-keygen":
        for line in text.splitlines():
            if line.startswith("# public key: "):
                print(line.removeprefix("# public key: "))
                return 0
        return 1
    if os.environ.get("FAKE_AGE_FAIL"):
        print("age: error: no identity matched any of the recipients", file=sys.stderr)
        return 1
    data = Path(arguments[-1]).read_bytes()
    if not data.startswith(b"age:"):
        print("age: error: not an age file", file=sys.stderr)
        return 1
    Path(arguments[arguments.index("-o") + 1]).write_bytes(data.removeprefix(b"age:"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
