"""Desktop installer for a prebuilt Portlin image."""

from __future__ import annotations

import argparse
import json
import glob
import os
import socket
import subprocess
import sys
import tempfile
import re
import threading
from pathlib import Path
from queue import Empty, SimpleQueue

from . import __version__, buildinfo, flash
from .layout import format_size

AUTHORIZE_MAC = """on run argv
    set commandText to ""
    repeat with arg in argv
        set commandText to commandText & " " & quoted form of (contents of arg)
    end repeat
    return do shell script commandText with administrator privileges
end run"""


HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")
USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
PRESEED_FIELDS = (
    ("hostname", "Computer name"),
    ("full_name", "Full name"),
    ("username", "Username"),
    ("keyboard", "Keyboard layout"),
    ("locale", "Language"),
    ("timezone", "Time zone"),
    ("wifi_ssid", "Wi-Fi network"),
    ("wifi_password", "Wi-Fi password"),
)
# Never written to the settings file: it would sit there in plain text long after the drive is made.
UNSAVED = {"wifi_password"}
KEYBOARDS = ("us", "gb", "de", "fr", "es", "it", "pt", "br", "ch", "se", "no", "dk", "fi", "nl", "be",
             "pl", "cz", "hu", "ru", "jp", "kr")
LOCALES = ("en_US.UTF-8", "en_GB.UTF-8", "de_DE.UTF-8", "fr_FR.UTF-8", "es_ES.UTF-8", "it_IT.UTF-8",
           "pt_BR.UTF-8", "pt_PT.UTF-8", "nl_NL.UTF-8", "sv_SE.UTF-8", "pl_PL.UTF-8", "ru_RU.UTF-8",
           "ja_JP.UTF-8", "ko_KR.UTF-8", "zh_CN.UTF-8")


def settings_path() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home())
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "Portlin Installer" / "settings.json"


def load_settings(path: Path | None = None) -> dict:
    try:
        settings = json.loads((path or settings_path()).read_text())
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def save_settings(settings: dict, path: Path | None = None) -> None:
    path = path or settings_path()
    kept = dict(settings, preseed={key: value for key, value in settings.get("preseed", {}).items()
                                   if key not in UNSAVED})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(kept, indent=2) + "\n")
    except OSError:
        pass


def image_folders() -> list[Path]:
    """Where builds land: ./out, the out folder of the checkout this installer was built from, Downloads."""
    folders = [Path.cwd() / "out", buildinfo.REPO / "out"]
    try:
        from portlin_installer_build import OUT  # type: ignore[import-not-found]

        folders.append(Path(OUT))
    except ImportError:
        pass
    folders.append(Path.home() / "Downloads")
    unique = []
    for folder in folders:
        if folder.is_dir() and folder.resolve() not in unique:
            unique.append(folder.resolve())
    return unique


def latest_image() -> Path | None:
    """The newest Portlin image in image_folders(), skipping .img files that are not one."""
    candidates = sorted((path for folder in image_folders() for path in folder.glob("*.img") if path.is_file()),
                        key=lambda path: path.stat().st_mtime, reverse=True)
    for path in candidates:
        try:
            with flash.open_image(path) as source:
                flash.inspect_image(source)
        except (OSError, flash.FlashError):
            continue
        return path
    return None


def installer_identity() -> str:
    """Version and commit of this installer: stamped by build-installer.py, or read from the checkout."""
    try:
        from portlin_installer_build import COMMIT  # type: ignore[import-not-found,attr-defined]
    except ImportError:
        COMMIT = buildinfo.source_commit()
    return buildinfo.describe(__version__, COMMIT)


def host_timezone() -> str:
    if sys.platform == "win32":
        return ""
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return ""
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""


def timezones() -> list[str]:
    try:
        import zoneinfo

        return sorted(zone for zone in zoneinfo.available_timezones() if "/" in zone and not zone.startswith("Etc/"))
    except ImportError:
        return []


def preseed_problem(preseed: dict) -> str:
    if preseed.get("hostname") and not HOSTNAME_RE.match(preseed["hostname"]):
        return "Computer name: use letters, digits and hyphens, starting and ending with a letter or digit."
    if preseed.get("username") and not USERNAME_RE.match(preseed["username"]):
        return "Username: start with a lowercase letter, then lowercase letters, digits, - or _."
    if ":" in preseed.get("full_name", ""):
        return "Full name cannot contain ':'."
    password = preseed.get("wifi_password", "")
    if password and not 8 <= len(password) <= 63:
        return "Wi-Fi passwords are 8 to 63 characters."
    if password and not preseed.get("wifi_ssid"):
        return "Enter the Wi-Fi network name for that password."
    return ""


def describe_build(build: dict) -> str:
    parts = [f"portlin {buildinfo.describe(build.get('version', '?'), build.get('commit', ''))}"]
    if build.get("built"):
        parts.append("built " + build["built"].replace("T", " ").rstrip("Z") + " UTC")
    if build.get("encrypted"):
        parts.append("encrypted")
    return "  ·  ".join(parts)


def authorized_command(socket_path: str, drive: flash.Drive, image: Path, identity: tuple[int, ...],
                       setup_path: str = "", verify: bool = True, eject: bool = True):
    if getattr(sys, "frozen", False):
        worker = [sys.executable, "--flash-helper"]
    else:
        worker = [sys.executable, "-I", "-S", str(Path(flash.__file__).resolve())]
    worker.extend([socket_path, drive.path, str(drive.identity), str(image), json.dumps(identity),
                   setup_path, "1" if verify else "0", "1" if eject else "0"])
    if sys.platform == "darwin":
        return ["/usr/bin/osascript", "-e", AUTHORIZE_MAC, "--", *worker]
    return ["/usr/bin/pkexec", *worker]


def install(drive: flash.Drive, image: Path, identity: tuple[int, ...], updates: SimpleQueue,
            setup: bytes | None = None, verify: bool = True, eject: bool = True) -> None:
    """Run authorization and stream progress without blocking Tk's event loop."""
    try:
        if sys.platform == "win32":
            def report(*status):
                updates.put(("progress", *status))

            result = flash.flash(drive.path, drive.identity, str(image), identity, report, setup, verify, eject)
            updates.put(("success", result))
            return

        with tempfile.TemporaryDirectory(prefix="portlin-", dir="/tmp") as temp, \
                socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as progress:
            socket_path = str(Path(temp) / "progress")
            progress.bind(socket_path)
            progress.settimeout(0.15)
            setup_path = ""
            if setup:
                setup_path = str(Path(temp) / "setup.json")
                Path(setup_path).write_bytes(setup)
            command = authorized_command(socket_path, drive, image, identity, setup_path, verify, eject)
            with subprocess.Popen(command, env=flash.system_environment(),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                while True:
                    try:
                        payload = progress.recv(4096)
                    except TimeoutError:
                        if process.poll() is not None:
                            break
                        continue
                    updates.put(("progress", *json.loads(payload)))
                output, error = process.communicate()
                if process.returncode:
                    if process.returncode == 126 or "(-128)" in error:
                        updates.put(("cancelled", "Authorization cancelled."))
                        return
                    raise flash.FlashError(error.strip() or "The installer could not write the drive.")
                updates.put(("success", output.strip()))
    except (OSError, flash.FlashError, ValueError, subprocess.TimeoutExpired) as exc:
        updates.put(("error", str(exc)))


INK, PANEL, LINE, MUTED, PAPER, ACCENT = "#12161C", "#1A212B", "#2C3542", "#7C8B9E", "#E8EDF3", "#FF3355"

# The logo: the four GPT partitions at true rank order, root (the encrypted one) in the accent.
MARK_BARS = ((17.5, 10, MUTED), (27, 22, MUTED), (36.5, 30, MUTED), (46, 44, ACCENT))


def draw_mark(canvas, size: int) -> None:
    scale = size / 64
    canvas.create_rectangle(5 * scale, 5 * scale, 59 * scale, 59 * scale, outline=MUTED, width=max(1, 4 * scale))
    for top, width, colour in MARK_BARS:
        canvas.create_rectangle(7 * scale, top * scale, (7 + width) * scale, (top + 5) * scale,
                                fill=colour, width=0)


def apply_theme(window, mono: str) -> None:
    style = ttk.Style(window)
    style.theme_use("clam")
    style.configure(".", background=INK, foreground=PAPER, fieldbackground=PANEL, bordercolor=LINE,
                    lightcolor=LINE, darkcolor=LINE, troughcolor=PANEL, focuscolor=MUTED,
                    selectbackground=LINE, selectforeground=PAPER, insertcolor=PAPER)
    style.configure("TFrame", background=INK)
    style.configure("TLabelframe", background=PANEL, bordercolor=LINE, relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=INK, foreground=MUTED, font=(mono, 11))
    style.configure("TLabel", background=PANEL, foreground=PAPER)
    style.configure("Mono.TLabel", font=(mono, 12))
    style.configure("Muted.TLabel", foreground=MUTED)
    style.configure("TCheckbutton", background=PANEL, foreground=PAPER, indicatorbackground=INK,
                    indicatorforeground=PAPER, font=(mono, 12), focuscolor=PANEL)
    style.map("TCheckbutton", background=[("active", PANEL)], indicatorbackground=[("selected", LINE)])
    style.configure("TEntry", fieldbackground=PANEL, foreground=PAPER, insertcolor=PAPER, padding=4)
    style.configure("Status.TLabel", background=INK, foreground=MUTED, font=(mono, 12))
    style.configure("TButton", background=LINE, foreground=PAPER, bordercolor=LINE, padding=(14, 6),
                    relief="flat", font=(mono, 12), focusthickness=0, focuscolor=LINE)
    style.map("TButton", background=[("disabled", PANEL), ("pressed", MUTED), ("active", "#3A4554")],
              foreground=[("disabled", MUTED)])
    style.configure("Primary.TButton", background=PAPER, foreground=INK, bordercolor=PAPER,
                    padding=(20, 8), font=(mono, 12, "bold"), focuscolor=PAPER)
    style.map("Primary.TButton", background=[("disabled", PANEL), ("pressed", MUTED), ("active", "#FFFFFF")],
              foreground=[("disabled", MUTED)], bordercolor=[("disabled", LINE)])
    style.configure("TCombobox", arrowcolor=MUTED, padding=5, background=PANEL, bordercolor=LINE,
                    lightcolor=PANEL, darkcolor=PANEL, arrowsize=12)
    style.map("TCombobox", fieldbackground=[("readonly", PANEL), ("disabled", PANEL)],
              foreground=[("disabled", MUTED)], selectbackground=[("readonly", PANEL)],
              selectforeground=[("readonly", PAPER)], background=[("active", LINE)],
              bordercolor=[("focus", MUTED)], arrowcolor=[("disabled", LINE)])
    window.option_add("*TCombobox*Listbox.background", PANEL)
    window.option_add("*TCombobox*Listbox.foreground", PAPER)
    window.option_add("*TCombobox*Listbox.selectBackground", LINE)
    window.option_add("*TCombobox*Listbox.selectForeground", PAPER)
    window.option_add("*TCombobox*Listbox.font", (mono, 12))
    style.configure("Horizontal.TProgressbar", background=PAPER, troughcolor=PANEL, bordercolor=LINE,
                    lightcolor=PAPER, darkcolor=PAPER, thickness=4)


class Installer:
    def __init__(self, window: tk.Tk, image: Path | None, settings: dict) -> None:
        self.window = window
        self.settings = settings
        self.preseed: dict = dict(settings.get("preseed") or {})
        self.slot: dict | None = None
        self.image: Path | None = None
        self.identity: tuple[int, ...] | None = None
        self.drives: list[flash.Drive] = []
        self.updates: SimpleQueue = SimpleQueue()
        self.installing = False
        self.scanning = False
        self.image_text = tk.StringVar(value="Choose the raw .img file from a Portlin build.")
        self.drive_text = tk.StringVar(value="Looking for external drives…")
        self.status = tk.StringVar(value="Choose an image and a drive to continue.")
        self.build_text = tk.StringVar(value="")
        self.setup_text = tk.StringVar(value="")

        window.title("Portlin Installer")
        window.minsize(620, 640)
        window.configure(bg=INK)
        window.protocol("WM_DELETE_WINDOW", self.close)
        fonts = set(tkfont.families(window))
        display = "Futura" if "Futura" in fonts else "TkDefaultFont"
        mono = next((name for name in ("Menlo", "Consolas", "DejaVu Sans Mono") if name in fonts), "TkFixedFont")
        apply_theme(window, mono)
        self.mono = mono
        self.add_menus()

        self.display = display
        header = tk.Frame(window, bg=INK, padx=28, pady=24)
        header.pack(fill="x")
        mark = tk.Canvas(header, width=44, height=44, bg=INK, highlightthickness=0)
        mark.grid(row=0, column=0, rowspan=2, padx=(0, 14))
        draw_mark(mark, 44)
        tk.Label(header, text="Portlin", bg=INK, fg=PAPER, font=(display, 24, "bold")).grid(
            row=0, column=1, sticky="sw")
        tk.Label(header, text="Write a Portlin image to an external drive.", bg=INK, fg=MUTED,
                 font=(display, 13)).grid(row=1, column=1, sticky="nw")
        tk.Frame(window, bg=LINE, height=1).pack(fill="x")

        content = tk.Frame(window, bg=INK, padx=28, pady=22)
        content.pack(fill="both", expand=True)
        content.columnconfigure(0, weight=1)
        content.rowconfigure(3, weight=1)

        source = self.card(content, 0, "1", "image")
        name_row = tk.Frame(source, bg=PANEL)
        name_row.grid(row=1, column=0, sticky="w")
        tk.Label(name_row, textvariable=self.image_text, bg=PANEL, fg=PAPER, font=(mono, 13, "bold")).pack(
            side="left")
        self.latest_chip = tk.Label(name_row, text="latest", bg=LINE, fg=PAPER, font=(mono, 10), padx=6, pady=1)
        tk.Label(source, textvariable=self.build_text, bg=PANEL, fg=MUTED, font=(display, 12),
                 anchor="w", justify="left", wraplength=360).grid(row=2, column=0, sticky="w", pady=(4, 0))
        buttons = tk.Frame(source, bg=PANEL)
        buttons.grid(row=1, column=1, rowspan=2, sticky="e", padx=(12, 0))
        self.latest_button = ttk.Button(buttons, text="Use latest", command=self.use_latest_image)
        self.latest_button.pack(side="left", padx=(0, 8))
        self.browse = ttk.Button(buttons, text="Choose…", command=self.choose_image)
        self.browse.pack(side="left")

        destination = self.card(content, 1, "2", "target drive")
        self.drive_picker = ttk.Combobox(destination, state="disabled", width=30, font=(mono, 12))
        self.drive_picker.grid(row=1, column=0, sticky="ew")
        self.drive_picker.bind("<<ComboboxSelected>>", self.select_drive)
        self.refresh = ttk.Button(destination, text="Refresh", command=self.scan)
        self.refresh.grid(row=1, column=1, sticky="e", padx=(12, 0))
        tk.Label(destination, textvariable=self.drive_text, bg=PANEL, fg=MUTED, font=(display, 12),
                 anchor="w", justify="left", wraplength=480).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        checks = tk.Frame(destination, bg=PANEL)
        checks.grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 0))
        self.verify = tk.BooleanVar(value=settings.get("verify", True))
        self.eject = tk.BooleanVar(value=settings.get("eject", True))
        self.write_checks = [ttk.Checkbutton(checks, text="Verify after writing", variable=self.verify,
                                             command=self.save_write_settings)]
        if sys.platform == "darwin":
            self.write_checks.append(ttk.Checkbutton(checks, text="Eject when done", variable=self.eject,
                                                     command=self.save_write_settings))
        for check in self.write_checks:
            check.pack(side="left", padx=(0, 20))

        options = self.card(content, 2, "3", "first boot")
        tk.Label(options, textvariable=self.setup_text, bg=PANEL, fg=MUTED, font=(display, 12),
                 anchor="w", justify="left", wraplength=360).grid(row=1, column=0, sticky="w")
        self.configure_button = ttk.Button(options, text="Options…", command=self.open_options)
        self.configure_button.grid(row=1, column=1, sticky="e", padx=(12, 0))
        self.describe_setup()

        footer = tk.Frame(content, bg=INK)
        footer.grid(row=4, column=0, sticky="ew", pady=(18, 0))
        footer.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(footer, maximum=100, mode="determinate")
        self.progress.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        self.progress.grid_remove()
        tk.Label(footer, textvariable=self.status, bg=INK, fg=MUTED, font=(display, 12),
                 anchor="w", justify="left", wraplength=360).grid(row=1, column=0, sticky="w")
        self.start = ttk.Button(footer, text="Install Portlin", style="Primary.TButton",
                                command=self.confirm, state="disabled")
        self.start.grid(row=1, column=1, sticky="e", padx=(12, 0))

        self.use_latest = image is None
        if image is None:
            image = latest_image()
        if image is not None:
            self.load_image(image)
        self.scan()
        window.after(100, self.process_updates)

    def card(self, parent, row: int, number: str, title: str):
        frame = tk.Frame(parent, bg=PANEL, highlightbackground=LINE, highlightcolor=LINE,
                         highlightthickness=1, padx=18, pady=16)
        frame.grid(row=row, column=0, sticky="ew", pady=(0, 12))
        frame.columnconfigure(0, weight=1)
        heading = tk.Frame(frame, bg=PANEL)
        heading.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        tk.Label(heading, text=number, bg=PANEL, fg=MUTED,
                 font=(self.mono, 11, "bold")).pack(side="left", padx=(0, 8))
        tk.Label(heading, text=title, bg=PANEL, fg=MUTED, font=(self.mono, 11)).pack(side="left")
        return frame

    def save_write_settings(self) -> None:
        self.settings.update(verify=self.verify.get(), eject=self.eject.get())
        save_settings(self.settings)

    def use_latest_image(self) -> None:
        latest = latest_image()
        if latest is None:
            messagebox.showinfo("No image found", "No Portlin image was found in " +
                                ", ".join(str(folder) for folder in image_folders()) + ".", parent=self.window)
            return
        self.use_latest = True
        self.load_image(latest)

    def add_menus(self) -> None:
        menubar = tk.Menu(self.window)
        if sys.platform == "darwin":
            self.window.createcommand("tk::mac::ShowPreferences", self.open_options)
            self.window.createcommand("tkAboutDialog", self.about)
            menubar.add_cascade(menu=tk.Menu(menubar, name="apple"))
        else:
            help_menu = tk.Menu(menubar, tearoff=False)
            help_menu.add_command(label="About Portlin Installer", command=self.about)
            menubar.add_cascade(label="Help", menu=help_menu)
        self.window.configure(menu=menubar)

    def about(self) -> None:
        messagebox.showinfo(
            "About Portlin Installer",
            f"Portlin Installer {installer_identity()}\n\n"
            f"Python {sys.version.split()[0]}, Tk {self.window.tk.call('info', 'patchlevel')}\n"
            "https://github.com/sleep/Portlin",
            parent=self.window,
        )

    def describe_setup(self) -> None:
        answers = [label for key, label in PRESEED_FIELDS if self.preseed.get(key) and key != "wifi_password"]
        text = ("Preset: " + ", ".join(answers) + "." if answers
                else "The first-boot wizard asks for everything.")
        if answers and self.image and not self.slot:
            text += "  This image cannot take them."
        self.setup_text.set(text)

    def open_options(self) -> None:
        if self.installing:
            return
        OptionsDialog(self)

    def close(self) -> None:
        if self.installing:
            messagebox.showinfo("Installation in progress", "Keep Portlin Installer open until it finishes.",
                                parent=self.window)
        else:
            self.window.destroy()

    def choose_image(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self.window, title="Choose a Portlin disk image",
            filetypes=[("Portlin disk images", "*.img"), ("All files", "*")],
            initialdir=self.image.parent if self.image else Path.cwd(),
        )
        if filename:
            self.use_latest = False
            self.load_image(Path(filename))

    def load_image(self, path: Path) -> None:
        try:
            path = path.resolve(strict=True)
            with flash.open_image(path) as source:
                identity = flash.inspect_image(source)
        except (OSError, flash.FlashError) as exc:
            messagebox.showerror("Could not open image", str(exc), parent=self.window)
            return
        try:
            with flash.open_image(path) as source:
                found = flash.find_setup_slot(source)
        except OSError:
            found = None
        self.image = path
        self.identity = identity
        self.slot = found[1] if found else {}
        self.image_text.set(f"{path.name}  ·  {format_size(identity[2])}")
        self.build_text.set(describe_build(self.slot.get("build") or {}) if found else
                            "This image predates build details, so first-boot options cannot be preset.")
        if self.use_latest:
            self.latest_chip.pack(side="left", padx=(10, 0))
        else:
            self.latest_chip.pack_forget()
        self.describe_setup()
        self.status.set("Select a target drive, then choose Install Portlin.")
        self.progress.configure(value=0)
        self.update_controls()

    def scan(self) -> None:
        self.scanning = True
        previous = self.selected_drive()
        self.drive_text.set("Looking for external drives…")
        self.update_controls()
        threading.Thread(target=self.discover, args=(previous,), daemon=True).start()

    def discover(self, previous: flash.Drive | None) -> None:
        try:
            self.updates.put(("drives", flash.list_drives(), previous))
        except (OSError, ValueError, flash.FlashError, subprocess.TimeoutExpired) as exc:
            self.updates.put(("scan_error", str(exc)))

    def show_drives(self, drives: list[flash.Drive], previous: flash.Drive | None) -> None:
        self.scanning = False
        self.drives = drives
        self.drive_picker.configure(values=[
            f"{drive.name}  ·  {format_size(drive.size)}  ·  {drive.path}" for drive in drives
        ])
        self.drive_picker.set("")
        if previous:
            for index, drive in enumerate(drives):
                if (drive.path, drive.identity) == (previous.path, previous.identity):
                    self.drive_picker.current(index)
                    break
        self.update_controls()

    def selected_drive(self) -> flash.Drive | None:
        index = self.drive_picker.current()
        return self.drives[index] if 0 <= index < len(self.drives) else None

    def select_drive(self, _event) -> None:
        self.status.set("Review the drive before installing." if self.image
                        else "Choose a Portlin image to continue.")
        self.progress.configure(value=0)
        self.update_controls()

    def update_controls(self) -> None:
        drive = self.selected_drive()
        size = self.identity[2] if self.identity else 0
        problem = drive.problem(size) if drive else ""
        available = not self.scanning and not self.installing
        self.browse.configure(state="disabled" if self.installing else "normal")
        self.latest_button.configure(state="disabled" if self.installing else "normal")
        if self.use_latest:
            self.latest_button.pack_forget()
        elif not self.latest_button.winfo_ismapped():
            self.latest_button.pack(side="left", padx=(0, 8), before=self.browse)
        if self.installing:
            self.progress.grid()
        self.configure_button.configure(state="disabled" if self.installing else "normal")
        for check in self.write_checks:
            check.configure(state="disabled" if self.installing else "normal")
        self.refresh.configure(state="normal" if available else "disabled")
        self.drive_picker.configure(state="readonly" if available and self.drives else "disabled")
        self.start.configure(state="normal" if available and size and drive and not problem else "disabled")
        if not self.scanning:
            if drive:
                self.drive_text.set(problem or "Installing will erase all data on this drive.")
            elif self.drives:
                self.drive_text.set("Select the drive you want to erase and install Portlin on.")
            else:
                self.drive_text.set("Connect a USB drive or external disk, then refresh.")

    def confirm(self) -> None:
        drive = self.selected_drive()
        if self.installing or self.scanning or not drive or self.image is None or self.identity is None:
            return
        if drive.problem(self.identity[2]):
            return
        answer = simpledialog.askstring(
            "Erase target drive",
            f"All data on {drive.name} ({format_size(drive.size)}) will be erased.\n\n"
            f"Type {drive.path} to confirm.", parent=self.window,
        )
        if answer is None:
            return
        if answer.strip() != drive.path:
            self.status.set("Drive path did not match. Select Install Portlin to try again.")
            return
        setup = None
        if any(self.preseed.values()):
            if not self.slot:
                messagebox.showerror("Options not supported",
                                     "This image predates first-boot options. Clear them in Options, "
                                     "or choose a newer image.", parent=self.window)
                return
            setup = flash.render_setup_slot(self.slot.get("build") or {}, self.preseed)
        self.installing = True
        self.update_controls()
        self.progress.configure(value=0)
        self.status.set("Preparing target drive…" if sys.platform == "win32"
                        else "Waiting for administrator authorization…")
        threading.Thread(target=install, args=(drive, self.image, self.identity, self.updates, setup,
                                               self.settings.get("verify", True), self.settings.get("eject", True)),
                         daemon=True).start()

    def process_updates(self) -> None:
        while True:
            try:
                event, *parts = self.updates.get_nowait()
            except Empty:
                break
            if event == "drives":
                self.show_drives(*parts)
            elif event == "scan_error":
                self.show_drives([], None)
                self.drive_text.set("Could not read drives. Refresh to try again.")
                self.status.set(parts[0])
            elif event == "progress":
                self.show_progress(*parts)
            else:
                self.finish(event, parts[0])
        self.window.after(100, self.process_updates)

    def show_progress(self, phase: str, done: int, total: int) -> None:
        if total:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=100 * done / total)
            self.status.set(f"{phase}  ·  {format_size(done)} of {format_size(total)}")
        else:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
            self.status.set(f"{phase}…")

    def finish(self, event: str, detail: str) -> None:
        self.installing = False
        self.progress.stop()
        self.progress.configure(mode="determinate", value=100 if event == "success" else 0)
        if event == "error":
            self.status.set("Installation failed.")
            messagebox.showerror("Installation failed", detail, parent=self.window)
        else:
            self.status.set(detail)
        self.show_drives([], None)
        self.scan()


class OptionsDialog:
    def __init__(self, app: Installer) -> None:
        self.app = app
        window = self.window = tk.Toplevel(app.window)
        window.title("Options")
        window.configure(bg=INK)
        window.transient(app.window)
        window.resizable(False, False)
        body = ttk.Frame(window, padding=20)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)

        setup = ttk.LabelFrame(body, text="first boot", padding=14)
        setup.grid(row=0, column=0, sticky="ew")
        setup.columnconfigure(1, weight=1)
        ttk.Label(setup, text="Filled in ahead of time. The wizard still shows each step to confirm. "
                              "Leave a field empty to answer it at first boot.",
                  style="Muted.TLabel", wraplength=420).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        choices = {"keyboard": KEYBOARDS, "locale": LOCALES, "timezone": timezones()}
        self.values: dict[str, tk.StringVar] = {}
        for row, (key, label) in enumerate(PRESEED_FIELDS, start=1):
            ttk.Label(setup, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
            value = tk.StringVar(value=app.preseed.get(key, ""))
            self.values[key] = value
            if key in choices:
                field = ttk.Combobox(setup, textvariable=value, values=choices[key], width=30,
                                     font=(app.mono, 12))
            else:
                field = ttk.Entry(setup, textvariable=value, width=32, font=(app.mono, 12),
                                  show="•" if key == "wifi_password" else "")
            field.grid(row=row, column=1, sticky="ew", pady=3)
        zone = host_timezone()
        if zone:
            ttk.Button(setup, text="Use this computer's time zone",
                       command=lambda: self.values["timezone"].set(zone)).grid(
                row=len(PRESEED_FIELDS) + 1, column=1, sticky="w", pady=(6, 0))
        ttk.Label(setup, text="The Wi-Fi password is stored on the drive in plain text until first boot "
                              "finishes, and is never saved on this computer.",
                  style="Muted.TLabel", wraplength=420).grid(
            row=len(PRESEED_FIELDS) + 2, column=0, columnspan=2, sticky="w", pady=(10, 0))

        self.problem = tk.StringVar()
        footer = ttk.Frame(body)
        footer.grid(row=1, column=0, sticky="ew", pady=(14, 0))
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.problem, style="Status.TLabel", wraplength=260).grid(
            row=0, column=0, sticky="w")
        ttk.Button(footer, text="Clear", command=self.clear).grid(row=0, column=1, padx=(12, 0))
        ttk.Button(footer, text="Cancel", command=window.destroy).grid(row=0, column=2, padx=(8, 0))
        ttk.Button(footer, text="Save", style="Primary.TButton", command=self.save).grid(
            row=0, column=3, padx=(8, 0))
        window.bind("<Escape>", lambda _event: window.destroy())
        window.grab_set()

    def clear(self) -> None:
        for value in self.values.values():
            value.set("")

    def save(self) -> None:
        preseed = {key: value.get().strip() for key, value in self.values.items() if value.get().strip()}
        if problem := preseed_problem(preseed):
            self.problem.set(problem)
            return
        self.app.preseed = preseed
        self.app.settings["preseed"] = preseed
        save_settings(self.app.settings)
        self.app.describe_setup()
        self.window.destroy()


def main() -> int:
    global tk, filedialog, messagebox, simpledialog, ttk, tkfont
    if sys.argv[1:2] == ["--flash-helper"] and sys.platform in ("darwin", "linux"):
        return flash.helper_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", nargs="?", type=Path, help="Portlin .img file to preselect")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform not in ("darwin", "linux", "win32"):
        parser.exit(1, "Portlin Installer runs on macOS, Windows and Linux.\n")
    if sys.platform != "win32" and not args.self_test and os.geteuid() == 0:
        parser.exit(1, "Launch Portlin Installer as your desktop user. It requests administrator access when needed.\n")
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk
        from tkinter import font as tkfont
    except ImportError as exc:
        parser.exit(1, f"Portlin Installer needs Python with Tk support.\n{exc}\n")
    try:
        if args.self_test:
            tk.Tcl().eval("package present Tcl")
            if sys.platform == "win32":
                flash.list_drives()
            return 0
        window = tk.Tk()
    except tk.TclError as exc:
        parser.exit(1, f"Could not open the desktop window. Check that Python has working Tk support.\n{exc}\n")
    if sys.platform == "win32" and not flash.windows_admin():
        window.withdraw()
        messagebox.showerror("Administrator access required", "Run Portlin Installer as administrator.", parent=window)
        window.destroy()
        return 1
    settings = load_settings()
    Installer(window, args.image, settings)
    window.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
