"""Discover drives and write a Portlin disk image.

The GUI starts this file in an isolated Python interpreter with administrator
privileges. Keep the helper independent of the GUI and of user-installed modules.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

if sys.platform != "win32":
    import fcntl

SECTOR = 512
CHUNK = 4 * 1024**2
PARTITIONS = ("portlin-bios", "portlin-esp", "portlin-boot", "portlin-root")
DISKUTIL = "/usr/sbin/diskutil"
# From XNU's sys/disk.h and Linux's uapi/linux/fs.h.
DKIOCSYNCHRONIZECACHE = 0x20006416
BLKGETDISKSEQ = 0x80081280
BLKFLSBUF = 0x1261
# A fixed-size file on the ESP, portlin/setup.json, that the image build fills
# with its build details and the installer rewrites in place with first-boot
# answers. Same size before and after, so the FAT never needs editing: only the
# file's bytes change. It is found by its opening bytes at a sector boundary.
SETUP_SLOT_SIZE = 4096
SETUP_SLOT_MARKER = b'{"portlin_slot":"setup-v1",'
SETUP_SLOT_PATH = "portlin/setup.json"


class FlashError(Exception):
    pass


@dataclass(frozen=True)
class Drive:
    path: str
    name: str
    size: int
    sector: int
    identity: int | str
    mounted: bool = False
    device_path: str | None = None
    partitions: int = 0

    def problem(self, image_size: int) -> str:
        if self.mounted:
            return "Unmount all volumes on this drive, then refresh."
        if self.sector != SECTOR:
            return "Portlin images require a drive with 512-byte logical sectors."
        if self.size < image_size:
            return "This drive is too small for the selected image."
        return ""


def command(*args: str) -> bytes:
    result = subprocess.run(args, env=system_environment(), capture_output=True, timeout=30, check=False)
    if result.returncode:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise FlashError(detail or f"{Path(args[0]).name} failed ({result.returncode}).")
    return result.stdout


def system_environment() -> dict[str, str] | None:
    if sys.platform != "linux" or not getattr(sys, "frozen", False):
        return None
    # System programs should load their own libraries instead of the bundled ones.
    environment = os.environ.copy()
    original = environment.pop("LD_LIBRARY_PATH_ORIG", None)
    if original is None:
        environment.pop("LD_LIBRARY_PATH", None)
    else:
        environment["LD_LIBRARY_PATH"] = original
    return environment


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inspect_image(source) -> tuple[int, ...]:
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_size % SECTOR:
        raise FlashError("Choose a complete Portlin .img disk image.")
    source.seek(0)
    prefix = source.read(3 * SECTOR)
    if len(prefix) == 3 * SECTOR and prefix[510:520] == b"\x55\xaaEFI PART":
        table_lba, count, entry_size = struct.unpack_from("<QII", prefix, SECTOR + 72)
        backup_lba = struct.unpack_from("<Q", prefix, SECTOR + 32)[0]
        if (table_lba, entry_size) == (2, 128) and count >= len(PARTITIONS):
            names = tuple(
                prefix[start + 56:start + 128].decode("utf-16-le", errors="replace").rstrip("\0")
                for start in range(2 * SECTOR, 3 * SECTOR, entry_size)
            )
            if names == PARTITIONS and backup_lba == info.st_size // SECTOR - 1:
                source.seek(info.st_size - SECTOR)
                if source.read(8) == b"EFI PART":
                    source.seek(0)
                    return file_identity(info)
    raise FlashError("Choose a complete Portlin .img disk image, such as out/portlin.img.")


def render_setup_slot(build: dict, preseed: dict | None = None) -> bytes:
    data = json.dumps({"portlin_slot": "setup-v1", "build": build, "preseed": preseed or {}},
                      separators=(",", ":")).encode()
    if len(data) >= SETUP_SLOT_SIZE:
        raise FlashError("The setup options are too long to fit on the drive.")
    return data + b" " * (SETUP_SLOT_SIZE - 1 - len(data)) + b"\n"


def parse_setup_slot(data: bytes) -> dict | None:
    if len(data) != SETUP_SLOT_SIZE or not data.startswith(SETUP_SLOT_MARKER):
        return None
    try:
        slot = json.loads(data)
    except ValueError:
        return None
    return slot if isinstance(slot, dict) else None


def esp_range(source) -> tuple[int, int]:
    source.seek(2 * SECTOR + 128)
    entry = source.read(128)
    first, last = struct.unpack_from("<QQ", entry, 32)
    return first * SECTOR, (last + 1) * SECTOR


def find_setup_slot(source) -> tuple[int, dict] | None:
    """Locate the setup slot on the image's ESP, or None for an image built before it existed."""
    start, end = esp_range(source)
    position = start
    try:
        while position < end:
            source.seek(position)
            chunk = source.read(min(CHUNK, end - position))
            if not chunk:
                break
            found = chunk.find(SETUP_SLOT_MARKER)
            while found != -1:
                offset = position + found
                if offset % SECTOR == 0:
                    source.seek(offset)
                    slot = parse_setup_slot(source.read(SETUP_SLOT_SIZE))
                    if slot is not None:
                        return offset, slot
                found = chunk.find(SETUP_SLOT_MARKER, found + 1)
            position += len(chunk)
        return None
    finally:
        source.seek(0)


def mac_media_id(name: str) -> int:
    """Registry IDs change when a disk is detached and its BSD name reused."""
    kit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    kit.IOBSDNameMatching.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p]
    kit.IOBSDNameMatching.restype = ctypes.c_void_p
    kit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    kit.IOServiceGetMatchingService.restype = ctypes.c_uint32
    kit.IORegistryEntryGetRegistryEntryID.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint64)]
    kit.IOObjectRelease.argtypes = [ctypes.c_uint32]
    matching = kit.IOBSDNameMatching(0, 0, name.encode("ascii"))
    service = kit.IOServiceGetMatchingService(0, matching) if matching else 0
    if not service:
        raise FlashError(f"{name} is no longer connected.")
    try:
        identity = ctypes.c_uint64()
        if kit.IORegistryEntryGetRegistryEntryID(service, ctypes.byref(identity)):
            raise FlashError(f"Could not identify {name}.")
        return identity.value
    finally:
        kit.IOObjectRelease(service)


def mac_drives() -> list[Drive]:
    # Deferred: plistlib needs pyexpat, which is broken in some Homebrew Pythons
    # that build.py runs under.
    import plistlib

    listing = plistlib.loads(command(DISKUTIL, "list", "-plist", "external", "physical"))
    drives = []
    for name in listing.get("WholeDisks", []):
        if not re.fullmatch(r"disk[0-9]+", name):
            continue
        try:
            identity = mac_media_id(name)
            info = plistlib.loads(command(DISKUTIL, "info", "-plist", name))
            if (info.get("WholeDisk") is True and info.get("Internal") is False
                    and info.get("VirtualOrPhysical") == "Physical"
                    and info.get("WritableMedia", info.get("Writable")) is True
                    and mac_media_id(name) == identity):
                drives.append(Drive(
                    f"/dev/{name}", info.get("MediaName") or name,
                    int(info["TotalSize"]), int(info["DeviceBlockSize"]), identity,
                ))
        except FlashError:
            # Disk disappeared between listing and inspection.
            continue
    return drives


def has_mounts(node: dict) -> bool:
    return any(node.get("mountpoints") or []) or any(map(has_mounts, node.get("children") or []))


def linux_drives() -> list[Drive]:
    columns = "NAME,PATH,MODEL,TYPE,RM,TRAN,RO,SIZE,LOG-SEC,MAJ:MIN,MOUNTPOINTS"
    listing = json.loads(command("/usr/bin/lsblk", "--json", "--bytes", "--tree", "--output", columns))
    drives = []
    for node in listing["blockdevices"]:
        if node["type"] != "disk" or node["ro"]:
            continue
        if node["tran"] != "usb" and not node["rm"]:
            continue
        try:
            identity = int(Path("/sys/dev/block", node["maj:min"], "diskseq").read_text())
        except (OSError, ValueError):
            continue
        drives.append(Drive(
            node["path"], (node["model"] or node["name"]).strip(),
            int(node["size"]), int(node["log-sec"]), identity, has_mounts(node),
        ))
    return drives


def list_drives() -> list[Drive]:
    if sys.platform == "darwin":
        return mac_drives()
    if sys.platform == "linux":
        return linux_drives()
    if sys.platform == "win32":
        from . import windows_flash

        return windows_flash.drives()
    raise FlashError("Portlin Installer runs on macOS, Windows and Linux.")


def confirmed_drive(path: str, identity: int | str, image_size: int) -> Drive:
    for drive in list_drives():
        if (drive.path, drive.identity) == (path, identity):
            if problem := drive.problem(image_size):
                raise FlashError(problem)
            return drive
    raise FlashError("The selected drive changed or was disconnected. Refresh and select it again.")


def write_all(target: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(target, remaining)
        if written == 0:
            raise FlashError("The drive stopped accepting data.")
        remaining = remaining[written:]


def copy_and_verify(source, target: int, image_size: int, sync, report,
                    patch: tuple[int, bytes] | None = None, verify: bool = True) -> None:
    """Write the entire source, flush, and hash a fresh read of the same bytes.

    patch replaces that many bytes of the source at that offset as they pass.
    """
    written_hash = hashlib.sha256()
    read_hash = hashlib.sha256()
    report("Writing image", 0, image_size)
    done = 0
    while done < image_size:
        amount = min(CHUNK, image_size - done)
        data = source.read(amount)
        if len(data) != amount:
            raise FlashError("The image ended unexpectedly.")
        if patch and done < patch[0] + len(patch[1]) and patch[0] < done + amount:
            buffer = bytearray(data)
            low, high = max(done, patch[0]), min(done + amount, patch[0] + len(patch[1]))
            buffer[low - done:high - done] = patch[1][low - patch[0]:high - patch[0]]
            data = bytes(buffer)
        write_all(target, data)
        written_hash.update(data)
        done += len(data)
        report("Writing image", done, image_size)

    report("Flushing drive", 0, 0)
    sync(target)
    if not verify:
        return
    os.lseek(target, 0, os.SEEK_SET)
    report("Verifying drive", 0, image_size)
    done = 0
    while done < image_size:
        data = os.read(target, min(CHUNK, image_size - done))
        if not data:
            raise FlashError("The drive ended unexpectedly during verification.")
        read_hash.update(data)
        done += len(data)
        report("Verifying drive", done, image_size)
    if written_hash.digest() != read_hash.digest():
        raise FlashError("Verification failed. Data read from the drive differs from the image.")


def sync_drive(target: int) -> None:
    if sys.platform == "darwin":
        fcntl.ioctl(target, DKIOCSYNCHRONIZECACHE)
    else:
        os.fsync(target)
        # Discard Linux's block-device cache so verification reads the device.
        fcntl.ioctl(target, BLKFLSBUF)


def open_image(path: str | Path):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if sys.platform != "win32":
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    return os.fdopen(os.open(path, flags), "rb")


def write_image(source, target: int, drive: Drive, expected: tuple[int, ...], sync, report,
                patch: tuple[int, bytes] | None = None, verify: bool = True) -> None:
    size = expected[2]
    # Clear an existing backup GPT outside the image on a larger drive.
    tail = min(33 * SECTOR, drive.size - size)
    if tail:
        os.lseek(target, drive.size - tail, os.SEEK_SET)
        write_all(target, bytes(tail))
        os.lseek(target, 0, os.SEEK_SET)
    copy_and_verify(source, target, size, sync, report, patch, verify)
    if file_identity(os.fstat(source.fileno())) != expected:
        raise FlashError("The image changed during the write. Flash it again from a stable copy.")


def windows_admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def setup_patch(source, setup: bytes | None) -> tuple[int, bytes] | None:
    if not setup:
        return None
    if parse_setup_slot(setup) is None:
        raise FlashError("The setup options are malformed.")
    found = find_setup_slot(source)
    if found is None:
        raise FlashError("This image predates setup options. Build a newer image or clear them.")
    return found[0], setup


def flash(path: str, identity: int | str, image: str, expected: tuple[int, ...], report,
          setup: bytes | None = None, verify: bool = True, eject: bool = True) -> str:
    is_windows = sys.platform == "win32"
    done = "verified" if verify else "written without verification"
    privileged = windows_admin() if is_windows else os.geteuid() == 0
    if not privileged:
        raise FlashError("Administrator access is required to write to a drive.")
    with open_image(image) as source:
        if inspect_image(source) != expected:
            raise FlashError("The image changed after it was selected. Select it again.")
        size = expected[2]
        drive = confirmed_drive(path, identity, size)
        patch = setup_patch(source, setup)
        if is_windows:
            from . import windows_flash

            with windows_flash.open_target(drive, lambda: confirmed_drive(path, identity, size), report) as handle:
                target, sync = handle
                write_image(source, target, drive, expected, sync, report, patch, verify)
            return f"Portlin was {done}. Use Safely Remove Hardware before disconnecting the drive."

        is_mac = sys.platform == "darwin"
        flags = os.O_RDWR | os.O_NOFOLLOW
        if is_mac:
            report("Unmounting drive", 0, 0)
            command(DISKUTIL, "unmountDisk", path)
            drive = confirmed_drive(path, identity, size)
            raw_path = f"/dev/r{Path(path).name}"
            flags |= os.O_EXLOCK | os.O_NONBLOCK
        else:
            raw_path = path
            flags |= os.O_EXCL

        target = os.open(raw_path, flags)
        try:
            if is_mac:
                if (not stat.S_ISCHR(os.fstat(target).st_mode)
                        or mac_media_id(Path(path).name) != identity):
                    raise FlashError("The selected drive changed before writing.")
            else:
                sequence = bytearray(8)
                if not stat.S_ISBLK(os.fstat(target).st_mode):
                    raise FlashError("The target is no longer a whole drive.")
                fcntl.ioctl(target, BLKGETDISKSEQ, sequence)
                if struct.unpack("=Q", sequence)[0] != identity:
                    raise FlashError("The selected drive changed before writing.")
            write_image(source, target, drive, expected, sync_drive, report, patch, verify)
        finally:
            os.close(target)

    if is_mac and not eject:
        return f"Portlin was {done}. Eject the drive in Finder before disconnecting it."
    if is_mac:
        report("Ejecting drive", 0, 0)
        try:
            if mac_media_id(Path(path).name) == identity:
                command(DISKUTIL, "eject", path)
        except (FlashError, OSError, subprocess.TimeoutExpired):
            return f"Portlin was {done}. Eject the drive in Finder before disconnecting it."
    return f"Portlin was {done}. You can disconnect the drive and boot an x86-64 PC from it."


def helper(progress_path: str, path: str, identity: str, image: str, fingerprint: str,
           setup_path: str = "", verify: str = "1", eject: str = "1") -> str:
    setup = Path(setup_path).read_bytes() if setup_path else None
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as progress:
        progress.connect(progress_path)
        progress.setblocking(False)
        last_update = 0.0

        def report(phase: str, done: int, total: int) -> None:
            nonlocal last_update
            now = time.monotonic()
            if 0 < done < total and now - last_update < 0.15:
                return
            last_update = now
            try:
                progress.send(json.dumps([phase, done, total]).encode())
            except BlockingIOError:
                pass

        return flash(path, int(identity), image, tuple(json.loads(fingerprint)), report,
                     setup, verify == "1", eject == "1")


def helper_main(args: list[str]) -> int:
    try:
        if len(args) not in (5, 8):
            raise FlashError("The installer helper requires a progress socket, drive and image.")
        print(helper(*args))
    except (FlashError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(helper_main(sys.argv[1:]))
