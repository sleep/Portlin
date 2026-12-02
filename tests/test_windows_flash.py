import struct

import pytest

from portlin import flash, windows_flash

INTERFACE = r"\\?\usbstor#disk&ven_example#serial&0#{53f56307-b6bf-11d0-94f2-00a0c91efb8b}"
PHYSICAL = r"\\.\PhysicalDrive3"
VOLUME = r"\\?\Volume{af44b187-e7c0-4007-8cca-8fd370081d22}"


def disk(**changes):
    return {
        "Number": 3, "Bus": "USB", "DevicePath": INTERFACE, "Name": "USB disk",
        "UniqueId": "unique", "SerialNumber": "serial", "Size": 4096, "Sector": 512,
        "Partitions": 2, "IsBoot": False, "IsSystem": False, "IsOffline": False,
        "IsReadOnly": False, "IsClustered": False, **changes,
    }


@pytest.mark.parametrize("change", [
    {"IsBoot": True}, {"IsSystem": True}, {"IsOffline": True}, {"IsReadOnly": True},
    {"IsClustered": True}, {"Bus": "NVMe"}, {"DevicePath": PHYSICAL},
])
def test_windows_targets_exclude_system_and_unsuitable_disks(monkeypatch, change):
    monkeypatch.setattr(windows_flash, "powershell", lambda _: [disk(**change)])
    assert windows_flash.drives() == []


def test_windows_drive_identity_distinguishes_devices_reusing_a_disk_number(monkeypatch):
    monkeypatch.setattr(windows_flash, "powershell", lambda _: [disk()])
    first, = windows_flash.drives()
    assert first.path == PHYSICAL
    assert first.device_path == INTERFACE
    assert first.partitions == 2

    monkeypatch.setattr(windows_flash, "powershell", lambda _: [disk(SerialNumber="replacement")])
    monkeypatch.setattr(flash, "list_drives", windows_flash.drives)
    with pytest.raises(flash.FlashError, match="changed or was disconnected"):
        flash.confirmed_drive(first.path, first.identity, 4096)


def test_windows_volume_paths_prefer_guids_and_accept_drive_letters():
    paths = windows_flash.volume_paths([[VOLUME + "\\", "D:\\"], ["E:\\"], []])
    assert paths == [VOLUME, r"\\.\E:"]


def test_windows_rejects_unknown_mount_paths():
    with pytest.raises(flash.FlashError, match="could not be identified"):
        windows_flash.volume_paths([[r"C:\mount\folder"]])


def test_windows_volume_is_locked_before_dismount_and_must_belong_to_the_drive(monkeypatch):
    storage = windows_flash.WinStorage.__new__(windows_flash.WinStorage)
    calls = []

    def ioctl(_handle, operation, _size=0):
        calls.append(operation)
        return struct.pack("<I4xI4xqq", 1, 3, 1048576, 524288)

    monkeypatch.setattr(storage, "ioctl", ioctl)
    with pytest.raises(flash.FlashError, match="changed or spans"):
        storage.lock_volume(10, 4)
    assert calls == [windows_flash.IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS]
    calls.clear()
    storage.lock_volume(10, 3)
    assert calls == [
        windows_flash.IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
        windows_flash.FSCTL_LOCK_VOLUME,
        windows_flash.FSCTL_DISMOUNT_VOLUME,
    ]
