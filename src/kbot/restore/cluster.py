"""The isolated cluster of ``kbot_restore`` (02 §13.1, point 4, E4c-4a, point 1).

It is created from nothing for every restore and destroyed afterwards:
* ``initdb`` as ``kbot_restore``, its bootstrap superuser, with the locale of production
  (``libc``, ``C.UTF-8``, ``UTF8``, measured on 3 Dec 2026). The canonical fingerprints read
  the rows in primary-key order, and that order follows the collation, so a cluster with
  another one would compute other fingerprints from the same rows;
* its own socket directory, no TCP (``listen_addresses = ''``) and one rule in
  ``pg_hba.conf``: ``local all kbot_restore peer``;
* ``shared_buffers = 256MB``, to leave the memory to production, and
  ``max_locks_per_transaction = 256``, as in production, for the partitions.

The superuser, the port and the directory of the binaries are parameters only so that the
CI can run it as its own user."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from kbot.core.instancia import INSTANCE
from kbot.db.roles import DATABASE

BINDIR = Path("/usr/lib/postgresql/18/bin")
ROOT = INSTANCE.data / "restore"
SUPERUSER = "kbot_restore"
PORT = 5433
SETTINGS = "kbot_restore.conf"


class ClusterError(Exception):
    """A step of the isolated cluster failed; its output goes with the message."""


@dataclass(frozen=True)
class Cluster:
    root: Path = ROOT
    superuser: str = SUPERUSER
    port: int = PORT
    bindir: Path = BINDIR

    @property
    def data(self) -> Path:
        return self.root / "cluster"

    @property
    def socket(self) -> Path:
        return self.root / "socket"

    @property
    def log(self) -> Path:
        return self.root / "cluster.log"

    def dsn(self, dbname: str = DATABASE) -> str:
        return f"host={self.socket} port={self.port} dbname={dbname} user={self.superuser}"

    def _run(self, command: Sequence[str]) -> str:
        done = subprocess.run(  # noqa: S603 - a fixed program with arguments, no shell
            [str(self.bindir / command[0]), *command[1:]],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
        if done.returncode != 0:
            raise ClusterError(f"{command[0]} failed ({done.returncode}): {done.stderr.strip()}")
        return done.stdout

    def running(self) -> bool:
        return (self.data / "postmaster.pid").exists()

    def destroy(self) -> None:
        """Stops the cluster if it runs and removes it, with its socket directory. Also after
        a run that was cut: nothing of a previous cluster survives (E4C4-04)."""
        if self.running():
            # A stale pid file of a dead server: the directory goes anyway.
            with contextlib.suppress(ClusterError):
                self._run(["pg_ctl", "stop", "-D", str(self.data), "-m", "immediate", "-w"])
        for path in (self.data, self.socket):
            if path.exists():
                shutil.rmtree(path)
        self.log.unlink(missing_ok=True)

    def create(self) -> None:
        """A new cluster, empty and started."""
        self.destroy()
        self.socket.mkdir(mode=0o700)
        self._run(
            [
                "initdb",
                "-D",
                str(self.data),
                "-U",
                self.superuser,
                "--auth-local=peer",
                "--auth-host=reject",
                "--encoding=UTF8",
                "--locale-provider=libc",
                "--locale=C.UTF-8",
                "--no-instructions",
            ]
        )
        (self.data / "pg_hba.conf").write_text(
            f"local all {self.superuser} peer\n", encoding="utf-8"
        )
        (self.data / SETTINGS).write_text(
            "listen_addresses = ''\n"
            f"unix_socket_directories = '{self.socket}'\n"
            f"port = {self.port}\n"
            "shared_buffers = '256MB'\n"
            "max_locks_per_transaction = 256\n",
            encoding="utf-8",
        )
        with (self.data / "postgresql.conf").open("a", encoding="utf-8") as conf:
            conf.write(f"\ninclude '{SETTINGS}'\n")
        self.start()

    def start(self) -> None:
        self._run(["pg_ctl", "start", "-D", str(self.data), "-l", str(self.log), "-w", "-t", "300"])

    def stop(self) -> None:
        if self.running():
            self._run(["pg_ctl", "stop", "-D", str(self.data), "-m", "fast", "-w", "-t", "300"])

    def stop_quietly(self) -> None:
        """Stops it at the end of a run, whatever happened; an error here hides nothing,
        because the cleaning of ``root`` removes the cluster anyway."""
        with contextlib.suppress(ClusterError, OSError):
            self.stop()

    def halt(self) -> None:
        """Stops it at once, from the space guard: the step under way fails (E4C4-06)."""
        with contextlib.suppress(ClusterError, OSError):
            if self.running():
                self._run(["pg_ctl", "stop", "-D", str(self.data), "-m", "immediate", "-w"])

    def size(self) -> int:
        """Bytes of the cluster on disk, for the factors of the space estimate."""
        return sum(p.stat().st_size for p in self.data.rglob("*") if p.is_file())
