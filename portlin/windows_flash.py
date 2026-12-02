"""Windows USB disk discovery and locked raw access for the installer."""

from __future__ import annotations

import ctypes
import json
import os
import re
import struct
import subprocess
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as wt
from pathlib import Path

from .flash import Drive, FlashError

PHYSICAL_DRIVE = re.compile(r"\\\\\.\\PhysicalDrive([0-9]+)", re.IGNORECASE)
DISK_INTERFACE = re.compile(r"\\\\\?\\[^\\]+#\{53f56307-b6bf-11d0-94f2-00a0c91efb8b\}", re.IGNORECASE)
VOLUME_GUID = re.compile(r"\\\\\?\\Volume\{[0-9a-f-]{36}\}\\?", re.IGNORECASE)
VOLUME_LETTER = re.compile(r"[A-Z]:\\?", re.IGNORECASE)

GENERIC_READ_WRITE = 0xC0000000
FILE_SHARE_READ_WRITE = 3
OPEN_EXISTING = 3
FILE_FLAG_WRITE_THROUGH = 0x80000000
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_DISMOUNT_VOLUME = 0x00090020
IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
ERROR_ALREADY_EXISTS = 183

STORAGE_SESSION = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Import-Module ([IO.Path]::Combine($PSHOME, 'Modules\Storage\Storage.psd1'))
"""

DISK_QUERY = r"""
$disks = @(Storage\Get-Disk | ForEach-Object {
    [pscustomobject]@{
        Number = $_.Number
        DevicePath = $_.Path
        UniqueId = $_.UniqueId
        SerialNumber = $_.SerialNumber
        Name = $_.FriendlyName
        Bus = $_.BusType.ToString()
        Size = $_.Size
        Sector = $_.LogicalSectorSize
        Partitions = $_.NumberOfPartitions
        IsBoot = $_.IsBoot
        IsSystem = $_.IsSystem
        IsOffline = $_.IsOffline
        IsReadOnly = $_.IsReadOnly
        IsClustered = $_.IsClustered
    }
})
ConvertTo-Json -InputObject $disks -Compress
"""


def powershell(script: str):
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise FlashError("Could not locate Windows PowerShell.")
    executable = Path(buffer.value, "WindowsPowerShell", "v1.0", "powershell.exe")
    completed = subprocess.run(
        [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", STORAGE_SESSION + script],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW, check=False,
    )
    if completed.returncode != 0:
        raise FlashError(completed.stderr.strip() or "Windows could not query its storage devices.")
    return json.loads(completed.stdout)


def drives() -> list[Drive]:
    result = []
    for disk in powershell(DISK_QUERY):
        if str(disk["Bus"]).lower() not in ("usb", "sd", "mmc", "7", "12", "13"):
            continue
        if any(disk.get(flag) is not False for flag in
               ("IsBoot", "IsSystem", "IsOffline", "IsReadOnly", "IsClustered")):
            continue
        interface = disk["DevicePath"] or ""
        if not DISK_INTERFACE.fullmatch(interface):
            continue
        size, sector = int(disk["Size"]), int(disk["Sector"])
        identity = json.dumps([interface.casefold(), disk["UniqueId"], disk["SerialNumber"], size, sector])
        result.append(Drive(
            rf"\\.\PhysicalDrive{int(disk['Number'])}", disk["Name"] or "External drive",
            size, sector, identity, device_path=interface, partitions=int(disk["Partitions"]),
        ))
    return result


def volume_paths(partitions: list[list[str]]) -> list[str]:
    paths = []
    for partition in partitions:
        guid = next((path.rstrip("\\") for path in partition if VOLUME_GUID.fullmatch(path)), None)
        if guid:
            paths.append(guid)
            continue
        letter = next((path[:2] for path in partition if VOLUME_LETTER.fullmatch(path)), None)
        if letter:
            paths.append("\\\\.\\" + letter)
        elif partition:
            raise FlashError("Windows reported a mounted volume that could not be identified.")
    return list(dict.fromkeys(paths))


def partition_volumes(number: int, count: int) -> list[str]:
    if count == 0:
        return []
    partitions = powershell(rf"""
$partitions = @(Storage\Get-Partition -DiskNumber {number} | ForEach-Object {{
    [pscustomobject]@{{ Paths = @($_.AccessPaths | Where-Object {{ $_ }}) }}
}})
ConvertTo-Json -InputObject $partitions -Compress
""")
    if len(partitions) != count:
        raise FlashError("The target partition layout changed. Refresh and select the drive again.")
    return volume_paths([part["Paths"] for part in partitions])


class WinStorage:
    def __init__(self) -> None:
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateFileW.argtypes = [
            wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE,
        ]
        api.CreateFileW.restype = wt.HANDLE
        api.CloseHandle.argtypes = [wt.HANDLE]
        api.DeviceIoControl.argtypes = [
            wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD, wt.LPVOID, wt.DWORD,
            ctypes.POINTER(wt.DWORD), wt.LPVOID,
        ]
        api.FlushFileBuffers.argtypes = [wt.HANDLE]
        api.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
        api.CreateMutexW.restype = wt.HANDLE
        api.ReleaseMutex.argtypes = [wt.HANDLE]
        self.api = api

    @contextmanager
    def lock_installer(self):
        lock = self.api.CreateMutexW(None, True, r"Global\PortlinInstallerFlash")
        error = ctypes.get_last_error()
        if not lock:
            raise ctypes.WinError(error)
        try:
            if error == ERROR_ALREADY_EXISTS:
                raise FlashError("Another Portlin Installer window is already writing a drive.")
            try:
                yield
            finally:
                self.api.ReleaseMutex(lock)
        finally:
            self.api.CloseHandle(lock)

    def open(self, path: str, flags: int = 0) -> int:
        handle = self.api.CreateFileW(
            path, GENERIC_READ_WRITE, FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, flags, None,
        )
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def ioctl(self, handle: int, operation: int, size: int = 0) -> bytes:
        output = ctypes.create_string_buffer(size) if size else None
        received = wt.DWORD()
        if not self.api.DeviceIoControl(handle, operation, None, 0, output, size,
                                        ctypes.byref(received), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return output.raw[:received.value] if output is not None else b""

    def lock_volume(self, handle: int, disk_number: int) -> None:
        extents = self.ioctl(handle, IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, 32)
        if len(extents) != 32 or struct.unpack_from("<I4xI", extents) != (1, disk_number):
            raise FlashError("A target volume changed or spans multiple physical disks.")
        self.ioctl(handle, FSCTL_LOCK_VOLUME)
        self.ioctl(handle, FSCTL_DISMOUNT_VOLUME)

    def flush(self, handle: int) -> None:
        if not self.api.FlushFileBuffers(handle):
            raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def open_target(drive: Drive, recheck, report):
    """Keep each volume locked and the exact PnP disk open until verification ends."""
    import msvcrt

    number = int(PHYSICAL_DRIVE.fullmatch(drive.path)[1])
    api = WinStorage()
    with ExitStack() as handles:
        handles.enter_context(api.lock_installer())
        disk = api.open(drive.device_path, FILE_FLAG_WRITE_THROUGH)
        close_disk = ExitStack()
        handles.enter_context(close_disk)
        close_disk.callback(api.api.CloseHandle, disk)
        _, actual_number, _ = struct.unpack("<III", api.ioctl(disk, IOCTL_STORAGE_GET_DEVICE_NUMBER, 12))
        length, = struct.unpack("<Q", api.ioctl(disk, IOCTL_DISK_GET_LENGTH_INFO, 8))
        if (actual_number, length) != (number, drive.size):
            raise FlashError("The selected drive changed before writing.")
        report("Locking drive volumes", 0, 0)
        for path in partition_volumes(number, drive.partitions):
            volume = api.open(path)
            handles.callback(api.api.CloseHandle, volume)
            api.lock_volume(volume, number)
        current = recheck()
        if current.partitions != drive.partitions:
            raise FlashError("The selected drive changed before writing.")
        target = msvcrt.open_osfhandle(disk, os.O_RDWR | os.O_BINARY)
        # The CRT owns the Win32 handle once open_osfhandle succeeds.
        close_disk.pop_all()
        handles.callback(os.close, target)
        yield target, lambda fd: api.flush(msvcrt.get_osfhandle(fd))
