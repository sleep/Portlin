import io
import json
import os
import plistlib
import struct

import pytest

from portlin import flash


def portlin_image(path):
    data = bytearray(64 * flash.SECTOR)
    data[510:520] = b"\x55\xaaEFI PART"
    struct.pack_into("<Q", data, 512 + 32, 63)
    struct.pack_into("<QII", data, 512 + 72, 2, 128, 128)
    for index, name in enumerate(flash.PARTITIONS):
        start = 1024 + index * 128 + 56
        label = name.encode("utf-16-le")
        data[start:start + len(label)] = label
    data[-512:-504] = b"EFI PART"
    path.write_bytes(data)
    return data


def test_image_requires_portlin_layout_and_complete_backup_table(tmp_path):
    path = tmp_path / "portlin.img"
    data = portlin_image(path)
    with path.open("rb") as source:
        assert flash.inspect_image(source) == flash.file_identity(path.stat())
        assert source.tell() == 0
    path.write_bytes(data[:-512])
    with path.open("rb") as source, pytest.raises(flash.FlashError, match="complete Portlin"):
        flash.inspect_image(source)


def test_copy_and_verify_writes_all_bytes_and_reports_both_phases(tmp_path, monkeypatch):
    data = b"portlin" * 300
    reports = []
    monkeypatch.setattr(flash, "CHUNK", 512)
    with (tmp_path / "target").open("w+b") as target:
        flash.copy_and_verify(io.BytesIO(data), target.fileno(), len(data), os.fsync,
                              lambda *report: reports.append(report))
        target.seek(0)
        assert target.read() == data
    assert ("Writing image", len(data), len(data)) in reports
    assert ("Verifying drive", len(data), len(data)) in reports


def test_verification_detects_corruption_after_the_write(tmp_path):
    def corrupt(target):
        os.lseek(target, 0, os.SEEK_SET)
        os.write(target, b"x")
        os.fsync(target)

    with (tmp_path / "target").open("w+b") as target:
        with pytest.raises(flash.FlashError, match="Verification failed"):
            flash.copy_and_verify(io.BytesIO(b"portlin"), target.fileno(), 7, corrupt, lambda *_: None)


def test_drive_replaced_at_same_device_path_is_refused(monkeypatch):
    replacement = flash.Drive("/dev/sdb", "USB drive", 8192, 512, 2)
    monkeypatch.setattr(flash, "list_drives", lambda: [replacement])
    with pytest.raises(flash.FlashError, match="changed or was disconnected"):
        flash.confirmed_drive("/dev/sdb", 1, 4096)


@pytest.mark.parametrize(("size", "sector", "mounted", "problem"), [
    (8192, 512, True, "Unmount"),
    (8192, 4096, False, "logical sectors"),
    (2048, 512, False, "too small"),
])
def test_incompatible_target_is_refused(monkeypatch, size, sector, mounted, problem):
    drive = flash.Drive("/dev/sdb", "USB drive", size, sector, 1, mounted)
    monkeypatch.setattr(flash, "list_drives", lambda: [drive])
    with pytest.raises(flash.FlashError, match=problem):
        flash.confirmed_drive(drive.path, drive.identity, 4096)


def test_mac_discovery_refuses_internal_and_read_only_whole_disks(monkeypatch):
    def diskutil(_program, verb, _flag, name, *_):
        if verb == "list":
            return plistlib.dumps({"WholeDisks": ["disk0", "disk1", "disk2", "disk2s1"]})
        return plistlib.dumps({
            "WholeDisk": True, "Internal": name == "disk0", "WritableMedia": name != "disk1",
            "VirtualOrPhysical": "Physical", "TotalSize": 8192, "DeviceBlockSize": 512,
        })

    monkeypatch.setattr(flash, "command", diskutil)
    monkeypatch.setattr(flash, "mac_media_id", lambda _: 1)
    assert flash.mac_drives() == [flash.Drive("/dev/disk2", "disk2", 8192, 512, 1)]


def test_linux_discovery_keeps_mount_status_from_partitions(monkeypatch):
    internal = {"type": "disk", "ro": False, "rm": False, "tran": "nvme"}
    usb = {
        "type": "disk", "ro": False, "rm": False, "tran": "usb", "path": "/dev/sdb",
        "model": "USB SSD", "size": 8192, "log-sec": 512, "maj:min": "8:16",
        "children": [{"mountpoints": ["/media/usb"]}],
    }
    monkeypatch.setattr(flash, "command", lambda *_: json.dumps({"blockdevices": [internal, usb]}))
    monkeypatch.setattr(flash.Path, "read_text", lambda _: "2\n")
    assert flash.linux_drives() == [flash.Drive("/dev/sdb", "USB SSD", 8192, 512, 2, True)]


def image_with_slot(path, slot_sector=40):
    data = portlin_image(path)
    entry = 1024 + 128
    struct.pack_into("<QQ", data, entry + 32, 34, 50)
    slot = flash.render_setup_slot({"version": "0.1.2", "commit": "abc1234"})
    start = slot_sector * flash.SECTOR
    data[start:start + len(slot)] = slot
    path.write_bytes(data)
    return data, start


def test_setup_slot_round_trips_at_a_fixed_size():
    slot = flash.render_setup_slot({"version": "1"}, {"hostname": "box"})
    assert len(slot) == flash.SETUP_SLOT_SIZE
    assert flash.parse_setup_slot(slot)["preseed"] == {"hostname": "box"}


def test_setup_slot_refuses_answers_that_overflow_it():
    with pytest.raises(flash.FlashError, match="too long"):
        flash.render_setup_slot({}, {"full_name": "x" * flash.SETUP_SLOT_SIZE})


def test_setup_slot_is_found_on_the_esp_only_at_sector_boundaries(tmp_path):
    path = tmp_path / "portlin.img"
    _, start = image_with_slot(path)
    with path.open("rb") as source:
        offset, slot = flash.find_setup_slot(source)
    assert offset == start
    assert slot["build"]["commit"] == "abc1234"


def test_an_image_without_a_slot_has_none(tmp_path):
    path = tmp_path / "portlin.img"
    data = portlin_image(path)
    struct.pack_into("<QQ", data, 1024 + 128 + 32, 34, 50)
    path.write_bytes(data)
    with path.open("rb") as source:
        assert flash.find_setup_slot(source) is None


def test_patch_replaces_bytes_across_chunk_boundaries(tmp_path, monkeypatch):
    monkeypatch.setattr(flash, "CHUNK", 512)
    data = bytes(4 * 512)
    patch = (300, b"y" * 600)
    with (tmp_path / "target").open("w+b") as target:
        flash.copy_and_verify(io.BytesIO(data), target.fileno(), len(data), os.fsync,
                              lambda *_: None, patch)
        target.seek(0)
        written = target.read()
    assert written == bytes(300) + b"y" * 600 + bytes(len(data) - 900)


def test_skipping_verification_never_reads_the_drive_back(tmp_path):
    reports = []
    with (tmp_path / "target").open("w+b") as target:
        flash.copy_and_verify(io.BytesIO(b"portlin"), target.fileno(), 7, os.fsync,
                              lambda *report: reports.append(report), verify=False)
    assert not any(phase == "Verifying drive" for phase, *_ in reports)
