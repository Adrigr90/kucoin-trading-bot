"""``strategy_version`` = commit + hash of the parameters (``02`` §12.3.3).

* **Commit:** the 40 hexadecimal characters of the commit of the code that runs. If a file
  that git follows has uncommitted changes, there is no version, and nothing is recorded as
  of a version. Files git does not follow are not part of any commit and do not count.
* **Parameters:** a JSON object with the family, its timeframes, the regime and every
  parameter of the ficha. Periods and counts are integers; thresholds and multiples are
  ``Decimal``, in canonical text (§5.7).
* **Hash:** SHA-256, in hexadecimal, of the canonical JSON of RFC 8785 (``kbot.core.jcs``),
  as for ``config.risk_limits``.
* **Text:** ``<commit>+<hash>``.

**The version for the risk** (``02`` §6.11.12, F4E4-17): ``<code identity>+<hash>``, where
the code identity is the SHA-256 of the listing of the executable code at the commit
(``src/``, ``pyproject.toml`` and ``uv.lock``). Publishing a parameter set, its record and
report, its approval or a migration changes no file of that listing, so the strategy that
runs after the publication keeps the version for which ``T_max`` was measured; any change of
the code or of its dependencies, or of the parameters, gives another one.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from kbot.core.jcs import canonicalize

COMMIT = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
# The executable code and its locked dependencies: what the version for the risk covers.
CODE_PATHS = ("src", "pyproject.toml", "uv.lock")


class NoVersion(RuntimeError):
    """The code that runs has no version: uncommitted changes, or no commit to name."""


def params_hash(params: Mapping[str, object]) -> str:
    return hashlib.sha256(canonicalize(params)).hexdigest()


def strategy_version(commit: str, params: Mapping[str, object]) -> str:
    if not COMMIT.fullmatch(commit):
        raise ValueError(f"a commit is 40 lowercase hexadecimal characters, got {commit!r}")
    return f"{commit}+{params_hash(params)}"


def code_identity(repository: Path, commit: str) -> str:
    """SHA-256 of ``git ls-tree -r -z --full-tree <commit> -- src pyproject.toml uv.lock``:
    the mode, the type, the object and the path of every file of the executable code.

    Of the very bytes git writes, never decoded nor stripped (F4E4-18): a path that is not
    ASCII gives the same identity whatever the encoding of the machine."""
    if not COMMIT.fullmatch(commit):
        raise ValueError(f"a commit is 40 lowercase hexadecimal characters, got {commit!r}")
    git = shutil.which("git")
    if git is None:
        raise NoVersion("git is not available, so the code cannot be known")
    listing = _git_bytes(
        git, repository, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *CODE_PATHS
    )
    if not listing:
        raise NoVersion(f"{commit} has no executable code under {', '.join(CODE_PATHS)}")
    return hashlib.sha256(listing).hexdigest()


def risk_version(code: str, params: Mapping[str, object]) -> str:
    """The version of the strategy for the risk: ``<code identity>+<hash>`` (§6.11.12)."""
    if not SHA256.fullmatch(code):
        raise ValueError(f"a code identity is 64 lowercase hexadecimal characters, got {code!r}")
    return f"{code}+{params_hash(params)}"


def risk_version_of(repository: Path, version: str) -> str:
    """The version for the risk of a strategy version of §12.3.3 (``<commit>+<hash>``): the
    code identity of its commit, with the same hash of the parameters."""
    commit, plus, digest = version.partition("+")
    if not plus or not COMMIT.fullmatch(commit) or not SHA256.fullmatch(digest):
        raise ValueError(f"not a strategy version: {version!r}")
    return f"{code_identity(repository, commit)}+{digest}"


def repository_commit(repository: Path) -> str:
    """The commit checked out in ``repository``. Raises ``NoVersion`` if a followed file
    has uncommitted changes."""
    git = shutil.which("git")
    if git is None:
        raise NoVersion("git is not available, so the commit cannot be known")
    commit = _git(git, repository, "rev-parse", "HEAD")
    if _git(git, repository, "status", "--porcelain", "--untracked-files=no"):
        raise NoVersion("the working tree has uncommitted changes: there is no version")
    if not COMMIT.fullmatch(commit):
        raise NoVersion(f"unexpected commit {commit!r}")
    return commit


def _git_bytes(git: str, repository: Path, *arguments: str) -> bytes:
    """What git writes, byte for byte."""
    done = subprocess.run(  # noqa: S603 - git found by shutil.which, fixed arguments
        [git, "-C", str(repository), *arguments], capture_output=True, check=False
    )
    if done.returncode != 0:
        error = done.stderr.decode("utf-8", errors="replace").strip()
        raise NoVersion(f"git {' '.join(arguments)} failed: {error}")
    return done.stdout


def _git(git: str, repository: Path, *arguments: str) -> str:
    done = subprocess.run(  # noqa: S603 - git found by shutil.which, fixed arguments
        [git, "-C", str(repository), *arguments], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise NoVersion(f"git {' '.join(arguments)} failed: {done.stderr.strip()}")
    return done.stdout.strip()
