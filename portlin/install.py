"""The fast half: lay out a target, unpack the rootfs, make it bootable.

The structure of this module is one long sequence of destructive steps, each of
which registers its own undo on an ExitStack as it succeeds. If step nine fails,
steps eight through one unwind in exact reverse: unmount the ESP, unmount /boot,
unmount root, close the LUKS mapping, detach the loop device, remove the temp
mountpoint. Leaving a dangling /dev/mapper entry or a bound chroot behind is the
kind of failure that costs someone an afternoon, so the unwinding is not
best-effort, it is the design.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import __version__, buildinfo, crypto, templates
from . import package as pkg
from .chroot import Chroot
from .config import WriteConfig
from .errors import TargetError
from .flash import SETUP_SLOT_PATH, render_setup_slot
from .layout import (
    ROLE_BIOS,
    LABEL_BOOT,
    LABEL_ESP,
    LABEL_ROOT,
    MAPPER_NAME,
    ROLE_BOOT,
    ROLE_ESP,
    ROLE_ROOT,
    PartitionPlan,
    plan_partitions,
    sgdisk_argv,
)
from .runner import Runner
from .target import Target, open_target

log = logging.getLogger("portlin")

# How long to wait for partition device nodes after rewriting the table.
PARTITION_WAIT_SECONDS = 10

# Where the kernel publishes every block device it knows about, including the
# major:minor needed to create a node by hand.
SYSFS_BLOCK = Path("/sys/class/block")

# Where udev publishes filesystem-UUID symlinks. grub-mkconfig consults this
# directory to decide whether it may use root=UUID= instead of a device path.
BY_UUID = Path("/dev/disk/by-uuid")

DRY_UUIDS = {
    "root": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    "boot": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    "esp": "CCCC-CCCC",
}

# Where the two frozen pieces of remote unlock land. The second has to carry
# Debian's name: that is what makes it the script that boots instead of the one
# dropbear-initramfs ships.
REMOTE_UNLOCK_HOOK = "etc/initramfs-tools/hooks/portlin-remote-unlock"
REMOTE_UNLOCK_PREMOUNT = "etc/initramfs-tools/scripts/init-premount/dropbear"

# The initramfs SSH server's host key, which has to differ from the system
# sshd's: the initramfs sits on the plaintext /boot. ed25519 alone; every
# client of this decade speaks it, and dropbear's hook copies whatever is here.
REMOTE_UNLOCK_HOST_KEY = "/etc/dropbear/initramfs/dropbear_ed25519_host_key"


def write_stick(cfg: WriteConfig, runner: Runner) -> None:
    if not runner.dry_run and not cfg.rootfs.exists():
        raise TargetError(f"rootfs tarball not found: {cfg.rootfs}")

    with ExitStack() as stack:
        target = stack.enter_context(
            open_target(cfg.target, runner, image_size=cfg.image_size)
        )
        plan = plan_partitions(target.size_bytes(), encrypted=cfg.encrypt)

        log.info("partitioning %s", target.device)
        _partition(runner, target.device, plan)
        _await_partitions(runner, target, plan)

        esp_dev = target.partition(plan.by_role(ROLE_ESP).number)
        boot_dev = target.partition(plan.by_role(ROLE_BOOT).number)
        root_part = target.partition(plan.by_role(ROLE_ROOT).number)

        luks_uuid = ""
        if cfg.encrypt:
            log.info("creating the LUKS2 container")
            assert cfg.passphrase is not None
            crypto.luks_format(runner, root_part, cfg.passphrase, label=cfg.label)
            luks_uuid = crypto.luks_uuid(runner, root_part)
            # Registered before opening so it unwinds after every unmount.
            stack.callback(crypto.luks_close, runner, name=MAPPER_NAME)
            root_dev = crypto.luks_open(runner, root_part, cfg.passphrase)
        else:
            root_dev = root_part

        log.info("creating filesystems")
        _make_filesystems(runner, esp_dev, boot_dev, root_dev)

        mountpoint = _make_mountpoint(runner)
        stack.callback(_rmdir, runner, mountpoint)
        _mount_tree(stack, runner, mountpoint, root_dev, boot_dev, esp_dev)

        log.info("unpacking %s", cfg.rootfs)
        _unpack(runner, cfg.rootfs, mountpoint)

        uuids = {
            "root": _blkid_uuid(runner, root_dev, DRY_UUIDS["root"]),
            "boot": _blkid_uuid(runner, boot_dev, DRY_UUIDS["boot"]),
            "esp": _blkid_uuid(runner, esp_dev, DRY_UUIDS["esp"]),
        }
        _write_target_config(runner, mountpoint, cfg, uuids, luks_uuid)
        _ensure_by_uuid_links(
            stack,
            runner,
            {uuids["root"]: root_dev, uuids["boot"]: boot_dev, uuids["esp"]: esp_dev},
        )

        log.info("generating the initramfs and installing GRUB")
        with Chroot(mountpoint, runner, network=False) as chroot:
            _remove_boot_splash(chroot)
            _remove_nvidia_firmware(chroot)
            _install_runtime(chroot)
            _remote_unlock_host_key(chroot)
            chroot.run(["update-initramfs", "-u", "-k", "all"])
            _install_grub(chroot, target.device)

        runner.run(["sync"])

    log.info("done")


def _partition(runner: Runner, device: str, plan: PartitionPlan) -> None:
    for argv in sgdisk_argv(device, plan):
        runner.run(argv)
    # The kernel does not necessarily notice a rewritten partition table on its
    # own, and udev needs a moment to create the new nodes. Both of these are
    # best-effort: partprobe can fail on a busy device and udevadm is absent
    # wherever there is no udev, in which case there is no race to settle.
    runner.run(["partprobe", device], check=False)
    runner.run(["udevadm", "settle"], check=False)


def _await_partitions(runner: Runner, target: Target, plan: PartitionPlan) -> None:
    """Block until the partition device nodes actually exist.

    Firing partprobe and hoping is the single most common source of "device does
    not exist" one line later, because node creation is asynchronous and the
    mechanisms differ by environment: udev on a normal desktop, devtmpfs alone in
    a container, and on a loop device nothing at all unless the table is
    explicitly re-read. Rather than guess which applies, wait for the observable
    outcome and nudge the kernel with partx if it has not happened.
    """
    if runner.dry_run:
        return

    expected = [
        target.partition(part.number)
        for part in plan.partitions
        if part.role != ROLE_BIOS  # never formatted, so its node is not needed
    ]
    deadline = time.monotonic() + PARTITION_WAIT_SECONDS
    nudges = [
        # First possibility: the kernel has not re-read the table at all.
        lambda missing: runner.run(["partx", "-a", target.device], check=False),
        # Second: the kernel knows about the partitions but nothing created the
        # nodes, because /dev is a plain tmpfs with no udev and no devtmpfs.
        lambda missing: _create_nodes_from_sysfs(runner, missing),
    ]

    while True:
        missing = [path for path in expected if not _node_is_current(path)]
        if not missing:
            return
        if nudges:
            nudges.pop(0)(missing)
            continue
        if time.monotonic() >= deadline:
            raise TargetError(
                f"partition nodes did not appear within {PARTITION_WAIT_SECONDS}s: "
                f"{', '.join(missing)}. The partition table was written, but the "
                f"kernel never exposed the partitions."
            )
        time.sleep(0.25)


def _ensure_by_uuid_links(
    stack: ExitStack, runner: Runner, mapping: dict[str, str]
) -> None:
    """Make /dev/disk/by-uuid entries exist for the target's filesystems.

    grub-mkconfig emits root=UUID=... only when /dev/disk/by-uuid/<uuid> is
    present: Debian's 10_linux does a literal `test -e` on that path and falls
    back to the raw device path when it fails. Those symlinks are udev's work, so
    anywhere without udev every unencrypted stick comes out with the build host's
    /dev/loopNpM in its boot line and boots on precisely nothing.

    Only links that do not already exist are created, and each is removed on the
    way out, so a host with a working udev is left exactly as it was found.
    """
    if runner.dry_run:
        return
    runner.run(["mkdir", "-p", str(BY_UUID)], check=False)
    for uuid, device in mapping.items():
        link = BY_UUID / uuid
        if link.is_symlink() or link.exists():
            continue
        log.debug("creating %s -> %s for grub-mkconfig", link, device)
        runner.run(["ln", "-s", device, str(link)], check=False)
        stack.callback(runner.run, ["rm", "-f", str(link)], check=False)


def _sysfs_device_number(name: str) -> tuple[int, int] | None:
    """The (major, minor) the kernel currently reports for a block device."""
    sysfs = SYSFS_BLOCK / name / "dev"
    try:
        major, minor = sysfs.read_text().strip().split(":")
        return int(major), int(minor)
    except (OSError, ValueError):
        return None


def _node_is_current(path: str) -> bool:
    """Whether ``path`` is a node that still points at the right device.

    Existence alone is not enough. Detaching and reattaching a loop device gets
    its partitions fresh minor numbers from the dynamic 259 pool, so a node left
    behind by an earlier attach is a perfectly valid block file pointing at
    nothing. Treating that as present produces "can't open blockdev" several
    steps later, which reads like failing hardware rather than a stale node.
    """
    node = Path(path)
    if not node.exists():
        return False
    expected = _sysfs_device_number(node.name)
    if expected is None:
        # Nothing to compare against, so trust what is there. This is the normal
        # case for a device whose name does not appear under /sys/class/block.
        return True
    status = node.stat()
    return (os.major(status.st_rdev), os.minor(status.st_rdev)) == expected


def _create_nodes_from_sysfs(runner: Runner, missing: list[str]) -> None:
    """Create block device nodes the way udev would, from sysfs.

    Every partition the kernel knows about has a /sys/class/block/<name>/dev
    file holding its major:minor. Normally udev reads that and calls mknod, and
    on a devtmpfs the kernel does it itself. In a container /dev is an ordinary
    tmpfs with neither, so the partitions exist to the kernel and are simply
    unreachable by path. Doing it by hand costs one mknod and makes portlin work
    in environments that have no udev at all.
    """
    for path in missing:
        name = Path(path).name
        number = _sysfs_device_number(name)
        if number is None:
            log.debug("%s is unknown to the kernel, not just missing a node", name)
            continue
        major, minor = number
        if Path(path).exists():
            # Stale: right name, wrong device. Remove it so mknod can succeed.
            log.debug("replacing stale node %s", path)
            runner.run(["rm", "-f", path], check=False)
        log.debug("creating %s as block device %d:%d", path, major, minor)
        runner.run(
            ["mknod", "--mode=0660", path, "b", str(major), str(minor)], check=False
        )


def _make_filesystems(runner: Runner, esp: str, boot: str, root: str) -> None:
    runner.run(["mkfs.vfat", "-F", "32", "-n", LABEL_ESP, esp])
    runner.run(["mkfs.ext4", "-q", "-F", "-L", LABEL_BOOT, boot])
    runner.run(["mkfs.ext4", "-q", "-F", "-L", LABEL_ROOT, root])


def _make_mountpoint(runner: Runner) -> Path:
    """A private mountpoint for the target tree.

    A dry run must not leave a stray directory behind, so it gets a nominal path
    that is never created.
    """
    if runner.dry_run:
        return Path("/tmp/portlin-mnt-dryrun")
    return Path(tempfile.mkdtemp(prefix="portlin-mnt-"))


def _mount_tree(
    stack: ExitStack,
    runner: Runner,
    mountpoint: Path,
    root: str,
    boot: str,
    esp: str,
) -> None:
    """Mount root, then /boot, then /boot/efi. LIFO unwind unmounts them in reverse."""
    _mount(stack, runner, root, mountpoint)
    runner.run(["mkdir", "-p", str(mountpoint / "boot")])
    _mount(stack, runner, boot, mountpoint / "boot")
    runner.run(["mkdir", "-p", str(mountpoint / "boot/efi")])
    _mount(stack, runner, esp, mountpoint / "boot/efi")


def _mount(stack: ExitStack, runner: Runner, source: str, destination: Path) -> None:
    runner.run(["mount", source, str(destination)])
    stack.callback(_umount, runner, destination)


def _umount(runner: Runner, path: Path) -> None:
    runner.run(["umount", str(path)], check=False)


def _rmdir(runner: Runner, path: Path) -> None:
    runner.run(["rmdir", str(path)], check=False)


def _unpack(runner: Runner, tarball: Path, destination: Path) -> None:
    runner.run(
        [
            "tar",
            "--numeric-owner",
            "--xattrs",
            "--xattrs-include=*",
            "--acls",
            "--checkpoint=2000",
            "--checkpoint-action=echo",
            "-I", "zstd -d",
            "-xf", str(tarball),
            "-C", str(destination),
        ]
    )


def _blkid_uuid(runner: Runner, device: str, dry_value: str) -> str:
    uuid = runner.output(
        ["blkid", "-s", "UUID", "-o", "value", device],
        dry_stdout=dry_value,
    )
    if not uuid:
        raise TargetError(f"could not read a filesystem UUID from {device}")
    return uuid


def _write_target_config(
    runner: Runner,
    mountpoint: Path,
    cfg: WriteConfig,
    uuids: dict[str, str],
    luks_uuid: str,
) -> None:
    runner.write_file(
        mountpoint / "etc/fstab",
        templates.render_fstab(
            root_uuid=uuids["root"],
            boot_uuid=uuids["boot"],
            esp_uuid=uuids["esp"],
        ),
    )
    if cfg.encrypt:
        # crypttab must exist before update-initramfs, because the cryptsetup
        # hook reads it to decide which unlock support to bake in. Written after
        # unpacking and before the chroot for exactly that reason.
        runner.write_file(
            mountpoint / "etc/crypttab",
            templates.render_crypttab(
                luks_uuid=luks_uuid, discard=cfg.discard, stash_passphrase=True
            ),
        )
        # The keyscript crypttab just named. It has to exist before
        # update-initramfs, whose cryptsetup hook copy_execs whatever path it
        # finds there; missing at that moment it never reaches the initramfs,
        # and the stick stops at an unlock prompt it cannot answer.
        from .rootfs import RESOURCES

        runner.write_file(
            mountpoint / templates.STASH_KEYSCRIPT.lstrip("/"),
            (RESOURCES / "firstboot" / "portlin-stash-passphrase").read_text(),
            mode=0o755,
        )
    # Rewritten here rather than trusted from the tarball so that a stick built
    # from an older rootfs still gets current boot settings. An unencrypted stick
    # is offered encryption on first boot; an encrypted one already made that
    # choice and must never be offered it again.
    runner.write_file(
        mountpoint / "etc/default/grub",
        templates.render_default_grub(offer_encryption=not cfg.encrypt),
    )
    # Stamped here rather than during build: the rootfs tarball is reusable for
    # months, so a version baked into it would describe the tarball rather than
    # the stick, and the update channel needs a version it can trust.
    commit = buildinfo.source_commit()
    runner.write_file(
        mountpoint / "etc/portlin-release",
        templates.render_os_release_extra(__version__, commit),
    )
    _install_boot_theme(runner, mountpoint, commit)
    _install_setup_slot(runner, mountpoint, commit, cfg.encrypt)


def _install_setup_slot(runner: Runner, mountpoint: Path, commit: str, encrypted: bool) -> None:
    """Reserve the ESP file the desktop installer reads build details from and fills with setup answers.

    Written directly rather than through write_file, whose chmod a vfat mount refuses.
    """
    build = {
        "version": __version__,
        "commit": commit,
        "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "encrypted": encrypted,
    }
    path = mountpoint / "boot/efi" / SETUP_SLOT_PATH
    runner.commands.append(["write-file", str(path)])
    if runner.dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(render_setup_slot(build))


def _install_boot_theme(runner: Runner, mountpoint: Path, commit: str) -> None:
    """Put the mark on the boot menu.

    Written here, before the chroot runs grub-mkconfig, because grub-mkconfig
    reads the theme directory to decide what to emit: a loadfont for every .pf2
    in it, an "insmod png" if it finds an image, and the theme path itself. A
    theme that lands afterwards produces a grub.cfg that points at nothing.

    Purely cosmetic, and deliberately unable to be anything else. Everything it
    touches is under /boot/grub/themes, so the worst a mistake here can do is
    drop GRUB back to the plain text menu it would have shown anyway.
    """
    from .rootfs import RESOURCES

    theme_dir = mountpoint / templates.GRUB_THEME_DIR.lstrip("/")
    runner.write_file(
        mountpoint / templates.GRUB_THEME.lstrip("/"),
        templates.render_boot_theme(
            (RESOURCES / "grub" / "theme.txt").read_text(), __version__, commit
        ),
    )
    # GRUB has no SVG renderer, so the mark ships as the one raster copy in the
    # tree; logo.svg serves everywhere a real toolkit is doing the drawing.
    runner.copy_file(RESOURCES / "grub" / "logo.png", theme_dir / "logo.png")
    # Named by theme.txt and by GRUB_BACKGROUND both, and it has to sit on /boot
    # for the second of those: 05_debian_theme caches a background that lives on
    # another filesystem into /boot/grub, and takes the direct path only when the
    # file is already there.
    runner.copy_file(
        RESOURCES / "grub" / "background.png", theme_dir / "background.png"
    )
    # Taken out of the stick's own grub-common rather than shipped with portlin,
    # so the font can never be a version this stick's GRUB cannot parse. Skipped
    # rather than fatal when it is absent: a missing font costs a themed menu,
    # and refusing to finish writing a drive over one would cost the drive.
    font = mountpoint / "usr/share/grub/unicode.pf2"
    if runner.dry_run or font.exists():
        runner.copy_file(font, theme_dir / "unicode.pf2")


def _remove_boot_splash(chroot: Chroot) -> None:
    """Remove plymouth.

    A boot splash exists to hide the boot log. On a stick that has to work on
    unfamiliar hardware, seeing the log is worth more than hiding it -- and
    plymouth costs far more than it gives here. It owns the console during boot,
    so the first-boot wizard has to wrestle it for the terminal; and
    plymouth-quit-wait blocks until plymouth exits, which on real hardware can
    deadlock against a display manager that is itself waiting for the wizard.

    Both problems disappear entirely when the splash is not there. Removal needs
    no network, so it happens at write time and applies to any cached rootfs.
    Done before update-initramfs so plymouth's initramfs hook goes with it.
    """
    chroot.run(
        ["apt-get", "purge", "-y", "plymouth", "plymouth-label"],
        check=False,
        env={"DEBIAN_FRONTEND": "noninteractive"},
    )


def _remove_nvidia_firmware(chroot: Chroot) -> None:
    """Remove firmware-nvidia-graphics.

    firmware-misc-nonfree recommends it, and NEVER_INSTALL in packages.py
    cannot stop a recommend, so a built rootfs carries 63 MB of NVIDIA GPU
    blobs that only make sense on the machines whose owners opt into the
    proprietary driver through the Software app. That entry installs the
    firmware itself; until then it is dead weight on every other stick.
    Purging needs no network, so it happens at write time and applies to any
    cached rootfs, the way plymouth's purge does.
    """
    chroot.run(
        ["apt-get", "purge", "-y", "firmware-nvidia-graphics"],
        check=False,
        env={"DEBIAN_FRONTEND": "noninteractive"},
    )


def _install_runtime(chroot: Chroot) -> None:
    """Install the first-boot wizard, and build and install the runtime packages.

    Deliberately here rather than in the rootfs build. The wizard and the
    packages are portlin's own code, so shipping whatever version was frozen
    into a cached tarball months ago is a footgun: a fixed wizard or a fixed
    command would silently not reach the stick until someone remembered to
    rebuild. Installing them at write time means the stick always carries the
    current code, and iterating on it costs a two-minute write instead of a
    twenty-minute debootstrap.
    """
    from .rootfs import (
        FINALISE_SCRIPT,
        FINALISE_UNIT,
        FIRSTBOOT_SCRIPT,
        FIRSTBOOT_SENTINEL,
        FIRSTBOOT_UNIT,
        RESOURCES,
    )

    chroot.write_file(
        FIRSTBOOT_SCRIPT,
        (RESOURCES / "firstboot" / "portlin-firstboot").read_text(),
        mode=0o755,
    )
    chroot.write_file(
        FIRSTBOOT_UNIT,
        (RESOURCES / "firstboot" / "portlin-firstboot.service").read_text(),
    )
    chroot.write_file(FIRSTBOOT_SENTINEL, "pending\n")
    chroot.run(["systemctl", "enable", "portlin-firstboot.service"])

    # Frozen tier, and installed on every stick including unencrypted ones: an
    # unencrypted stick is precisely the one that may be encrypted later, and
    # the finaliser is what makes that encryption survive a reboot.
    chroot.write_file(
        FINALISE_SCRIPT,
        (RESOURCES / "firstboot" / "portlin-finalise-encryption").read_text(),
        mode=0o755,
    )
    chroot.write_file(
        FINALISE_UNIT,
        (RESOURCES / "firstboot" / "portlin-finalise-encryption.service").read_text(),
    )
    chroot.run(["systemctl", "enable", "portlin-finalise-encryption.service"])

    # The initramfs side of the encryption offer. Installed on every stick,
    # including encrypted ones, so that a stick is never missing the machinery
    # it would need; it does nothing unless portlin.encrypt=ask is on the
    # kernel command line, which only unencrypted sticks get.
    chroot.write_file(
        "etc/initramfs-tools/hooks/portlin-encrypt",
        (RESOURCES / "firstboot" / "portlin-encrypt.hook").read_text(),
        mode=0o755,
    )
    chroot.write_file(
        "etc/initramfs-tools/scripts/local-top/portlin-encrypt",
        (RESOURCES / "firstboot" / "portlin-encrypt.local-top").read_text(),
        mode=0o755,
    )

    # The frozen half of remote unlock, on every stick for the same reason as
    # the encryption offer. The hook is the switch: dropbear-initramfs's own
    # hook puts its SSH server in every initramfs it builds, and this one
    # takes it out again unless /etc/portlin/remote-unlock.conf says on. The
    # boot script replaces Debian's of the same name (a script under /etc is
    # copied into the initramfs after the one under /usr/share) so that the
    # server is only started when a cable has a link; see the script itself.
    chroot.write_file(
        REMOTE_UNLOCK_HOOK,
        (RESOURCES / "firstboot" / "portlin-remote-unlock.hook").read_text(),
        mode=0o755,
    )
    chroot.write_file(
        REMOTE_UNLOCK_PREMOUNT,
        (RESOURCES / "firstboot" / "portlin-remote-unlock.init-premount").read_text(),
        mode=0o755,
    )

    _build_and_install_packages(chroot)


def _remote_unlock_host_key(chroot: Chroot) -> None:
    """Give this stick an initramfs SSH host key of its own.

    dropbear-initramfs generates host keys when it is installed, which is at
    build time, into a tarball that becomes many sticks; the build strips
    them again for that reason. Made here, before the initramfs is built, so
    that dropbear's hook finds a key and every stick identifies itself as
    itself. The key is on the stick whether or not remote unlock is ever
    switched on, which costs nothing: it only ever identifies the server,
    and it never reaches an initramfs while the feature is off.

    Skipped, rather than failed, on a rootfs built without dropbear.
    """
    if not chroot.runner.exists(["test", "-x", str(chroot.root / "usr/bin/dropbearkey")]):
        return
    chroot.run(
        [
            "sh", "-c",
            f"test -e {REMOTE_UNLOCK_HOST_KEY} || "
            f"{{ mkdir -p {Path(REMOTE_UNLOCK_HOST_KEY).parent} && "
            f"dropbearkey -t ed25519 -f {REMOTE_UNLOCK_HOST_KEY}; }}",
        ]
    )


def _has_desktop(chroot: Chroot) -> bool:
    """Whether the unpacked rootfs contains an Xfce session.

    Asked of the filesystem rather than the config, because ``write`` consumes
    a prebuilt tarball and the package groups that produced it belong to
    ``BuildConfig``. A tarball built with --minimal on one machine can be
    written on another that never saw those arguments, so the rootfs itself is
    the only honest source.

    Routed through the runner so it is recorded, and so a dry run reports the
    full desktop plan rather than silently dropping the wallpapers.
    """
    return chroot.runner.exists(
        ["test", "-x", str(chroot.root / "usr/bin/startxfce4")]
    )


def assemble_package(
    name: str,
    *,
    write: Callable[[str, str, int], None],
    copy: Callable[[str, Path], None],
    build: Callable[[], None],
    version: str | None = None,
) -> None:
    """Lay out one package's tree and build it, against either a chroot or the host.

    The one place text_files/binary_files/executable_paths turn into a .deb,
    so that a package this shares with ``cmd_package`` (built on the host, for
    CI) and one built here in a chroot (for ``write``) can never drift apart
    by having their assembly written twice. ``write``, ``copy`` and ``build``
    are the only place the two callers differ: where the tree gets written to
    and how dpkg-deb gets invoked against it.
    """
    for relative, content in pkg.text_files(name, version=version).items():
        mode = 0o755 if relative in pkg.executable_paths(name) else 0o644
        write(relative, content, mode)
    for relative, source in pkg.binary_files(name).items():
        copy(relative, source)
    build()


def _build_and_install_packages(chroot: Chroot) -> None:
    """Assemble portlin's own packages in the chroot and install them.

    Built here rather than committed as binaries or fetched over the network,
    so that write stays offline, the repository stays free of build products,
    and a stick can never receive a package older than the checkout that wrote
    it. The version carries a ~local suffix, which sorts below any published
    release, so the first apt upgrade replaces these with signed builds.
    """
    staging = "tmp/portlin-packages"
    names = list(pkg.PACKAGES)
    if not _has_desktop(chroot):
        # 23 MB of wallpaper on a --minimal stick with no desktop to show it.
        # Recommends rather than Depends is what makes leaving it out legal.
        names.remove("portlin-desktop")

    for name in names:
        root = f"{staging}/{name}"
        assemble_package(
            name,
            write=lambda relative, content, mode, root=root: chroot.write_file(
                f"{root}/{relative}", content, mode=mode
            ),
            copy=lambda relative, source, root=root: chroot.runner.copy_file(
                source, chroot.root / root / relative
            ),
            build=lambda root=root, name=name: chroot.run(
                ["dpkg-deb", "--build", f"/{root}", f"/{staging}/{name}.deb"]
            ),
        )

    # One transaction, so the dependencies between these three resolve against
    # each other. There is no network here and no archive to fall back on.
    chroot.apt(["install", *[f"/{staging}/{name}.deb" for name in names]])
    chroot.run(["rm", "-rf", f"/{staging}"])


def _install_grub(chroot: Chroot, device: str) -> None:
    """Install GRUB twice so the stick boots on both firmware families.

    The legacy pass writes core.img into the BIOS boot partition. The UEFI pass
    uses --removable, which places the bootloader at EFI/BOOT/BOOTX64.EFI, the
    fallback path every UEFI implementation probes on removable media. Without
    it the stick would only boot on machines whose firmware had previously been
    told about it.

    --no-nvram is the counterpart: it stops grub-install writing a boot entry
    into the build machine's own firmware, which would be both useless and rude.
    """
    chroot.run(
        [
            "grub-install",
            "--target=i386-pc",
            "--boot-directory=/boot",
            "--recheck",
            "--no-floppy",
            device,
        ]
    )
    chroot.run(
        [
            "grub-install",
            "--target=x86_64-efi",
            "--efi-directory=/boot/efi",
            "--boot-directory=/boot",
            "--removable",
            "--no-nvram",
            "--recheck",
        ]
    )
    chroot.run(["grub-mkconfig", "-o", "/boot/grub/grub.cfg"])
