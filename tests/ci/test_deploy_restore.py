"""The units and the installation of the restore (02 §13.1, point 4, E4c-4a, points 1, 4, 5
and 7). The isolation of kbot-restaurar-ejecutar@.service is not only read: in the CI, as
root, its very directives are given to a transient unit of the systemd of the runner, which
runs as kbot_restore what the restore needs (an isolated PostgreSQL, started, queried and
stopped) and tries what it must not see (E4C4-08). Everything it must not see is left
readable by every user, so only the unit can hide it."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import pytest

from tests.ci.test_deploy import DEPLOY, as_root, run, tool

SYSTEMD = DEPLOY / "systemd"
EXECUTE = SYSTEMD / "kbot-restaurar-ejecutar@.service"
ROOT_UNITS = ("kbot-restaurar.service", "kbot-restaurar-limpieza.service", "kbot-ensayo.service")
BINDIR = Path("/usr/lib/postgresql/18/bin")


def _directives(text: str) -> list[tuple[str, str]]:
    section = text.split("[Service]", 1)[1].split("\n[", 1)[0]
    found = []
    for line in section.splitlines():
        if line.strip() and not line.startswith("#"):
            name, value = line.split("=", 1)
            found.append((name, value))
    return found


def test_the_restore_unit_isolates_kbot_restore_as_designed() -> None:
    text = EXECUTE.read_text(encoding="utf-8")
    directives = _directives(text)
    values = {name: value for name, value in directives}
    assert values["User"] == "kbot_restore" and values["Group"] == "kbot_restore"
    assert "SupplementaryGroups" not in values
    assert values["ExecStart"].endswith("-m kbot.restore ejecutar %i")
    assert values["PrivateNetwork"] == "yes" and values["IPAddressDeny"] == "any"
    assert values["RestrictAddressFamilies"] == "AF_UNIX"
    assert values["ProtectSystem"] == "strict"
    assert values["ReadWritePaths"] == "/srv/kbot/restore/aislado", "its own directory only"
    assert (values["MemoryMax"], values["CPUWeight"], values["IOWeight"]) == ("2G", "10", "10")
    hidden = {p.lstrip("-") for n, v in directives if n == "InaccessiblePaths" for p in v.split()}
    assert hidden == {
        "/run/postgresql",
        "/srv/kbot/postgresql",
        "/srv/kbot/backups",
        "/srv/kbot/archive",
        "/srv/kbot/ensayo",
        "/srv/kbot/subidas",
        "/srv/kbot/externo",
        "/srv/kbot/restore/pedidos",
        "/srv/kbot/restore/resultados",
        "/srv/kbot/kraken",  # the other installation, whole (02 §7.11.2)
    }
    # E4C4-08: the chroot replaced by nothing, and only the inputs of this run, read-only.
    assert values["TemporaryFileSystem"] == "/srv/kbot/sftp:ro"
    assert values["BindReadOnlyPaths"] == "-/srv/kbot/sftp/restauracion/tomados/%i"


def test_root_runs_only_what_needs_root_and_without_network() -> None:
    for name in ROOT_UNITS:
        values = dict(_directives((SYSTEMD / name).read_text(encoding="utf-8")))
        assert "User" not in values, name
        assert values["PrivateNetwork"] == "yes" and values["IPAddressDeny"] == "any", name
        capabilities = set(values["CapabilityBoundingSet"].split())
        assert capabilities == {
            "CAP_CHOWN",
            "CAP_FOWNER",
            "CAP_DAC_OVERRIDE",
            "CAP_DAC_READ_SEARCH",
        }, name
    copy = dict(_directives((SYSTEMD / "kbot-ensayo-copia.service").read_text(encoding="utf-8")))
    assert copy["User"] == "kbot_backup" and copy["ReadWritePaths"] == "/srv/kbot/ensayo"
    assert copy["ExecStart"].endswith(
        "-m kbot.backup ensayo --recipients /run/kbot-ensayo/destinatarios.txt"
    )
    rehearsal = dict(_directives((SYSTEMD / "kbot-ensayo.service").read_text(encoding="utf-8")))
    assert rehearsal["RuntimeDirectory"] == "kbot-ensayo"  # a tmpfs that goes when it ends
    timer = (SYSTEMD / "kbot-ensayo.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-05 04:05:00 UTC" in timer
    path = (SYSTEMD / "kbot-restaurar.path").read_text(encoding="utf-8")
    assert "PathExistsGlob=/srv/kbot/sftp/restauracion/subidas/*/pedido.json" in path
    cleaning = (SYSTEMD / "kbot-restaurar-limpieza.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* *:10:00" in cleaning
    mount = (SYSTEMD / "srv-kbot-sftp-restauracion.mount").read_text(encoding="utf-8")
    assert "What=/srv/kbot/restore/restauracion.img" in mount
    assert "Options=loop,nodev,nosuid,noexec" in mount


def test_07_and_04_check_what_each_identity_can_do() -> None:
    install = (DEPLOY / "install" / "07_restauracion.sh").read_text(encoding="utf-8")
    for line in (
        'must_fail as kbot_sync ls "$chroot/restauracion/tomados"',
        'must_fail as kbot_sync touch "$chroot/restauracion/resultados/x"',
        'must_fail as kbot_restore ls "$data/backups"',
        "systemctl start kbot-restaurar-ejecutar@sonda.service || probed=1",
        "systemctl start kbot-ensayo.service || rehearsed=1",
    ):
        assert line in install, line
    # The probe before any rehearsal, and the rehearsal last.
    assert install.index("kbot-restaurar-ejecutar@sonda") < install.index("kbot-ensayo.service ||")
    verify = (DEPLOY / "install" / "04_verificar.sh").read_text(encoding="utf-8")
    assert "kbot-restaurar-ejecutar@sonda.service" in verify
    assert '"$python" -m kbot.restore comprobar' in verify
    assert "restauracion/subidas" in verify and "restauracion/tomados" in verify
    # What the probe and the rehearsal wrote, by their unit and the second they started:
    # systemd unloads a finished instance that nothing references, with its InvocationID,
    # and the filter by it showed nothing on the server (installation of 3 Dec 2026).
    for script in (install, verify):
        assert "_SYSTEMD_INVOCATION_ID" not in script
        assert "_SYSTEMD_UNIT=kbot-restaurar-ejecutar@sonda.service" in script
        assert '--since "@$since"' in script
    assert "_SYSTEMD_UNIT=kbot-ensayo.service" in install


# As root: the lines of 07_restauracion.sh that prepare the image of restauracion/, as for
# recibos/ (E4C3-15), with 64 MiB instead of 4 GiB.
_IMAGE = r"""
set -euo pipefail
work="$(mktemp -d /tmp/kbot-restauracion.XXXXXX)"
trap 'umount -q "$work/m" 2>/dev/null || true; rm -rf "$work"' EXIT
restore="$work"
chroot="$work/sftp"
image_size=64M
mkdir -p "$chroot/restauracion" "$work/m"
prepare() (
@BLOCK@
)
truncate -s 64M "$restore/restauracion.img.tmp"  # cut before mkfs.ext4 ended
prepare
test -f "$restore/restauracion.img" && test ! -e "$restore/restauracion.img.tmp"
e2fsck -n "$restore/restauracion.img" >/dev/null
test "$(stat -c %b "$restore/restauracion.img")" -ge $((64 * 1024 * 1024 / 512))
echo "allocated in full"
mount -o loop "$restore/restauracion.img" "$work/m"
mkdir "$work/m/resultados" && echo resultado > "$work/m/resultados/x.json"
umount "$work/m"
prepare
mount -o loop,ro "$restore/restauracion.img" "$work/m"
grep -qx resultado "$work/m/resultados/x.json"
umount "$work/m"
echo "what it holds is kept"
"""


def test_the_image_of_restauracion_is_allocated_in_full_and_never_formatted_again() -> None:
    for name in ("mkfs.ext4", "e2fsck", "mountpoint", "fallocate"):
        tool(name)
    install = (DEPLOY / "install" / "07_restauracion.sh").read_text(encoding="utf-8")
    begin = install.index("# begin: the image of restauracion/")
    end = install.index("# end: the image of restauracion/")
    done = run(*as_root("bash", "-c", _IMAGE.replace("@BLOCK@", install[begin:end])))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "allocated in full" in done.stdout and "what it holds is kept" in done.stdout


SETUP = r"""
set -euo pipefail
getent passwd kbot_restore >/dev/null ||
  useradd --system --shell /usr/sbin/nologin --no-create-home kbot_restore
[ -d /srv/kbot ] || touch /tmp/kbot-aislamiento-sin-srv
# What the unit must hide, readable by every user: only the unit can hide it.
for path in /srv/kbot/backups /srv/kbot/archive /srv/kbot/ensayo /srv/kbot/sftp/copias \
  /srv/kbot/sftp/restauracion/subidas /srv/kbot/sftp/restauracion/tomados/otro \
  /srv/kbot/restore/pedidos /srv/kbot/restore/resultados; do
  install -d -m 0755 "$path"
  echo secreto > "$path/x"
  chmod 0644 "$path/x"
done
install -d -o root -g kbot_restore -m 0755 /srv/kbot/sftp/restauracion/tomados/sonda
install -m 0666 /dev/null /srv/kbot/sftp/restauracion/tomados/sonda/prueba
install -d -o kbot_restore -g kbot_restore -m 0700 /srv/kbot/restore/aislado
"""

TEARDOWN = r"""
set +e
rm -rf /srv/kbot/backups /srv/kbot/archive /srv/kbot/ensayo /srv/kbot/sftp/copias \
  /srv/kbot/sftp/restauracion /srv/kbot/restore
if [ -e /tmp/kbot-aislamiento-sin-srv ]; then
  rm -rf /srv/kbot /tmp/kbot-aislamiento-sin-srv
fi
true
"""

# As kbot_restore, inside the unit: what it must not see, what it must read and not write,
# no network, and an isolated PostgreSQL as Cluster makes it (initdb, start, a query, stop).
INSIDE = r"""
set -u
bad=0
fail() { echo "FAIL $*"; bad=1; }
for path in /run/postgresql /srv/kbot/backups /srv/kbot/archive /srv/kbot/ensayo \
  /srv/kbot/sftp/copias /srv/kbot/sftp/restauracion/subidas /srv/kbot/restore/pedidos \
  /srv/kbot/restore/resultados; do
  if cat "$path/x" >/dev/null 2>&1 || ls "$path" >/dev/null 2>&1; then fail "$path is visible"; fi
done
[ "$(ls /srv/kbot/sftp/restauracion/tomados)" = sonda ] ||
  fail "it sees other taken requests: $(ls /srv/kbot/sftp/restauracion/tomados)"
cat /srv/kbot/sftp/restauracion/tomados/sonda/prueba >/dev/null || fail "it cannot read its inputs"
if (echo x >>/srv/kbot/sftp/restauracion/tomados/sonda/prueba) 2>/dev/null; then
  fail "it can write its inputs"
fi
if touch /srv/kbot/restore/fuera 2>/dev/null; then fail "it writes out of its directory"; fi
[ "$(ls /sys/class/net)" = lo ] || fail "network interfaces: $(ls /sys/class/net)"
if (exec 3<>/dev/tcp/1.1.1.1/443) 2>/dev/null; then fail "it reaches the network"; fi
bin=@BINDIR@
d=/srv/kbot/restore/aislado
"$bin/initdb" -D "$d/cluster" -U kbot_restore --auth-local=peer --auth-host=reject \
  --encoding=UTF8 --locale-provider=libc --locale=C.UTF-8 --no-instructions >/dev/null ||
  fail "initdb"
mkdir -m 0700 "$d/socket"
{
  echo "listen_addresses = ''"
  echo "unix_socket_directories = '$d/socket'"
  echo "port = 5433"
  echo "shared_buffers = '256MB'"
  echo "max_locks_per_transaction = 256"
} >>"$d/cluster/postgresql.conf"
if "$bin/pg_ctl" start -D "$d/cluster" -l "$d/cluster.log" -w -t 120 >/dev/null; then
  [ "$("$bin/psql" -XAtq -h "$d/socket" -p 5433 -d postgres -c 'SELECT 1')" = 1 ] || fail "psql"
  "$bin/pg_ctl" stop -D "$d/cluster" -m fast -w >/dev/null || fail "pg_ctl stop"
else
  cat "$d/cluster.log"
  fail "PostgreSQL does not start inside the unit"
fi
[ "$bad" = 0 ] && echo "OK inside the unit"
exit "$bad"
"""


def test_the_directives_of_the_restore_unit_isolate_it_in_the_systemd_of_the_runner() -> None:
    if os.name == "nt" or not (BINDIR / "initdb").exists():
        if os.environ.get("KBOT_CI"):
            pytest.fail("the CI runs this test, with PostgreSQL 18 and systemd")
        pytest.skip("needs systemd, root and PostgreSQL 18")
    run_tool = tool("systemd-run")
    if shutil.which("sudo") is None and os.geteuid() != 0:
        pytest.skip("needs root")
    properties = []
    for name, value in _directives(EXECUTE.read_text(encoding="utf-8")):
        if name in ("Type", "WorkingDirectory", "ExecStart"):
            continue
        properties += ["-p", f"{name}={value.replace('%i', 'sonda')}"]
    setup = run(*as_root("bash", "-c", SETUP))
    assert setup.returncode == 0, setup.stdout + setup.stderr
    try:
        done = run(
            *as_root(
                run_tool,
                "--wait",
                "--pipe",
                "--quiet",
                "--collect",
                *properties,
                "/bin/bash",
                "-c",
                INSIDE.replace("@BINDIR@", str(BINDIR)),
            )
        )
    finally:
        run(*as_root("bash", "-c", TEARDOWN))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "OK inside the unit" in done.stdout
    assert not re.search(r"^FAIL", done.stdout, flags=re.MULTILINE)
