"""A stable block device in front of a backup mapping (ADR 0030 §6).

`proxmox-backup-client map` does not reconnect after PBS was unreachable, and a
new mapping gets another `/dev/loopN`. QEMU keeps the backing device of an
overlay open, so it can't be pointed at a new path while the VM exists. A
device-mapper device can: its table is replaced underneath the open device.

    overlay.qcow2 -> /dev/mapper/resurgam-ir-<plan>-<slot> -> /dev/loopN

While there is no working mapping the table is `error`: every read fails at
once instead of hanging, and QEMU (`rerror=stop`) keeps the VM paused. The
`error` step is not optional: `map` refuses an archive that is still mapped
("cannot map twice"), so the old loop device has to be released first.

Everything is read-only: the overlay takes the writes.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

from resurgam_worker._subprocess import run_subprocess

_TIMEOUT_SECONDS = 30
_NAME_RE = re.compile(r"resurgam-ir-[0-9a-f-]{36}-[a-z0-9]{2,12}")
_LOOP_RE = re.compile(r"/dev/loop(\d+)")
_LOOP_MAJOR = "7"


class StableDeviceError(Exception):
    pass


def path_for(name: str) -> str:
    return f"/dev/mapper/{name}"


def _dmsetup(*args: str) -> subprocess.CompletedProcess:
    binary = shutil.which("dmsetup")
    if binary is None:
        raise StableDeviceError("dmsetup not found on PATH")
    return run_subprocess(
        [binary, *args],
        timeout=_TIMEOUT_SECONDS,
        on_timeout=lambda command, _code, error: StableDeviceError(f"{' '.join(command[1:3])}: {error}"),
    )


def _checked(*args: str) -> str:
    result = _dmsetup(*args)
    if result.returncode != 0:
        raise StableDeviceError(f"dmsetup {args[0]} failed: {(result.stderr or '').strip() or '(no stderr)'}")
    return result.stdout


def _check_name(name: str) -> None:
    if not _NAME_RE.fullmatch(name):
        raise StableDeviceError(f"unexpected device name {name!r}")


def _sectors(loop_device: str) -> int:
    match = _LOOP_RE.fullmatch(loop_device)
    if not match:
        raise StableDeviceError(f"{loop_device!r} is not a loop device")
    try:
        with open(f"/sys/class/block/loop{match.group(1)}/size") as handle:
            sectors = int(handle.read().strip())
    except (OSError, ValueError) as exc:
        raise StableDeviceError(f"can't read the size of {loop_device}: {exc}") from exc
    if sectors <= 0:
        raise StableDeviceError(f"{loop_device} is empty")
    return sectors


def create(name: str, loop_device: str) -> str:
    """Creates the device on top of `loop_device`; returns its path."""
    _check_name(name)
    _checked("create", name, "--readonly", "--table", f"0 {_sectors(loop_device)} linear {loop_device} 0")
    return path_for(name)


def exists(name: str) -> bool | None:
    """False when the device is gone (the node was restarted), None when
    device-mapper could not be asked."""
    try:
        result = _dmsetup("info", "-c", "--noheadings", "-o", "name", name)
    except StableDeviceError:
        return None
    if result.returncode == 0:
        return True
    return False if "does not exist" in (result.stderr or "").lower() else None


def _table(name: str) -> list[str]:
    return _checked("table", name).split()


def loop_device(name: str) -> str | None:
    """The loop device the table points at, None while it is `error`. The
    device holds that loop open, so its number can't have been reused."""
    fields = _table(name)
    if len(fields) >= 4 and fields[2] == "linear":
        major, _, minor = fields[3].partition(":")
        if major == _LOOP_MAJOR and minor.isdigit():
            return f"/dev/loop{minor}"
    return None


def _replace_table(name: str, table: str) -> None:
    _checked("reload", name, "--readonly", "--table", table)
    # Suspend waits for reads in flight; `--nolockfs` because nothing on the
    # host has a filesystem mounted from it.
    _checked("suspend", "--nolockfs", name)
    _checked("resume", name)


def disconnect(name: str) -> None:
    """Every read fails from now on; releases the loop device. The old `map`
    process must be dead first, or reads hanging in it block the suspend."""
    _check_name(name)
    fields = _table(name)
    if len(fields) >= 3 and fields[2] == "error":
        return
    _replace_table(name, f"0 {fields[1]} error")


def connect(name: str, loop_device: str) -> None:
    """Points the device at a new mapping of the same archive."""
    _check_name(name)
    expected, actual = int(_table(name)[1]), _sectors(loop_device)
    if actual != expected:
        raise StableDeviceError(f"{loop_device} has {actual} sectors, the disk has {expected}: not the same backup")
    _replace_table(name, f"0 {actual} linear {loop_device} 0")


def remove_holders(device: str) -> None:
    """Removes device-mapper devices the *host* put on top of a mapped disk.

    A guest's data disk can be an LVM physical volume as a whole. The host's
    udev rules activate such a volume group as soon as the loop device appears
    (`69-lvm.rules`, seen on Debian 13), and then hold the device open: it could
    neither be unmapped nor mapped again. Only what sits on this very device is
    touched, which can't be one of the host's own volumes."""
    holders = f"/sys/class/block/{block_name(device)}/holders"
    try:
        names = os.listdir(holders)
    except OSError:
        return
    for holder in names:
        try:
            with open(f"/sys/class/block/{holder}/dm/name") as handle:
                name = handle.read().strip()
        except OSError:
            continue
        if _NAME_RE.fullmatch(name):
            continue  # one of ours
        remove_holders(f"/dev/{holder}")
        _checked("remove", "--retry", name)


def remove(name: str) -> None:
    """Removes the device if it exists (`--retry`: something may still have it
    open for a moment after the VM is gone)."""
    _check_name(name)
    if exists(name) is False:
        return
    remove_holders(path_for(name))
    _checked("remove", "--retry", name)


def block_name(device: str) -> str:
    """`/dev/mapper/x` -> `dm-3`, `/dev/loop3` -> `loop3` (its name in /sys)."""
    return os.path.basename(os.path.realpath(device))
