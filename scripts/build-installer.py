#!/usr/bin/env python3
"""Compile and archive Portlin Installer on the current host."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist" / "installer"
WORK = ROOT / "build" / "installer"
# icon.svg is the source; icon.icns and icon.ico are rendered from it.
ICON = ROOT / "scripts" / "installer-icon"


def main() -> int:
    mode = {
        "darwin": ("macos", "Portlin Installer", [
            "--windowed", "--osx-bundle-identifier", "io.github.sleep.portlin.installer",
            "--icon", str(ICON / "icon.icns"),
        ]),
        "win32": ("windows", "Portlin Installer", ["--windowed", "--uac-admin", "--icon", str(ICON / "icon.ico")]),
        "linux": ("linux", "portlin-installer", []),
    }.get(sys.platform)
    if mode is None:
        sys.exit("Build on macOS, Windows or Linux.")
    system, name, options = mode
    machine = platform.machine().lower()
    arch = {"aarch64": "arm64", "amd64": "x86_64"}.get(machine, machine)
    environment = dict(os.environ, PYINSTALLER_CONFIG_DIR=str(WORK / "cache"))
    stamp = WORK / "stamp"
    stamp.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT))
    from portlin.buildinfo import source_commit

    (stamp / "portlin_installer_build.py").write_text(
        f"COMMIT = {source_commit()!r}\nOUT = {str(ROOT / 'out')!r}\n")
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--noupx",
        "--name", name, "--paths", str(ROOT), "--paths", str(stamp),
        "--hidden-import", "portlin_installer_build", "--distpath", str(DIST),
        "--workpath", str(WORK), "--specpath", str(WORK), *options,
        str(ROOT / "scripts" / "installer_entry.py"),
    ], cwd=ROOT, env=environment, check=True)

    base = DIST / f"portlin-installer-{system}-{arch}"
    if system == "macos":
        bundle = DIST / f"{name}.app"
        executable = bundle / "Contents" / "MacOS" / name
        subprocess.run([str(executable), "--self-test"], check=True)
        archive = base.with_suffix(".zip")
        subprocess.run(["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent",
                        str(bundle), str(archive)], check=True)
    elif system == "windows":
        executable = DIST / name / f"{name}.exe"
        subprocess.run([str(executable), "--self-test"], check=True, timeout=60)
        archive = Path(shutil.make_archive(str(base), "zip", root_dir=DIST, base_dir=name))
    else:
        executable = DIST / name / name
        subprocess.run([str(executable), "--self-test"], check=True)
        archive = base.with_suffix(".tar.gz")
        with tarfile.open(archive, "w:gz") as output:
            output.add(DIST / name, arcname=name, recursive=True)
    print(archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
