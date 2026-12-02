"""Checks on the artefacts shipped into the image.

These files run on the stick, not on the build host, so nothing here can execute
them. What can be verified is that they parse, and that the systemd unit carries
the directives the design depends on.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from portlin import package, packages

RESOURCES = Path(__file__).parent.parent / "portlin" / "resources" / "firstboot"
WIZARD = RESOURCES / "portlin-firstboot"
UNIT = RESOURCES / "portlin-firstboot.service"
FINALISE = RESOURCES / "portlin-finalise-encryption"
FINALISE_UNIT = RESOURCES / "portlin-finalise-encryption.service"


def _count(body: str, theme: str) -> int:
    """How many times a file names exactly this theme, not one starting with it.

    "Numix" is the default widget theme and also a prefix of "Numix-Circle" and
    "Numix-Light", which are icon themes. A plain substring count says a file
    gained a mention of the widget theme when all it gained was an icon theme
    whose name happens to start with the same six letters -- and the failure
    that produces is about the wrong file entirely.
    """
    return len(re.findall(rf"{re.escape(theme)}(?![\w-])", body))


def _names(body: str, theme: str) -> bool:
    return _count(body, theme) > 0


def module_constant(path: Path, name: str) -> str:
    """The value of a module-level string constant, without importing the file.

    These scripts cannot be imported here: they are named without a .py suffix
    and their module bodies expect an installed stick. Reading the assignment
    out of the syntax tree is how a test can hold the same string the script
    holds, rather than a copy of it that drifts.
    """
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{path.name} has no module-level {name}")


def load_function(path: Path, name: str, namespace: dict) -> object:
    """Lift one function out of a script that cannot be imported.

    Same obstacle as module_constant: no .py suffix, and a module body that
    expects an installed stick. Compiling a single definition on its own gets a
    test the real function rather than a restatement of it, which is what a
    claim about how it behaves at a terminal has to be made against.
    """
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            module = ast.Module(body=[node], type_ignores=[])
            exec(compile(module, str(path), "exec"), namespace)
            return namespace[name]
    raise AssertionError(f"{path.name} has no top-level {name}()")


def load_wizard():
    """The whole wizard as a module, for tests that need its real objects.

    Its module body only defines things -- the screen is not touched until
    main() calls ui.start() -- so loading it needs no terminal and no root.
    Each call loads a fresh copy, so a test can stub its functions freely.
    """
    import importlib.machinery
    import importlib.util
    import itertools

    name = f"portlin_firstboot_{next(_LOADS)}"
    loader = importlib.machinery.SourceFileLoader(name, str(WIZARD))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


_LOADS = __import__("itertools").count()


def security_rows(fb, *, luks=None, **answers):
    """The rows the security screen offers, by key, with their defaults."""
    state = fb.State()
    state.username, state.luks_device, state.has_desktop = "sam", luks, True
    for key, value in answers.items():
        setattr(state, key, value)
    offered = {}

    def settings(title, text, rows, **kwargs):
        offered.update({row.key: row for row in rows})
        return {row.key: row.value for row in rows}

    fb.ui.settings = settings
    fb.step_security(state)
    return offered


def summary_state(fb, **answers):
    """A finished set of answers, as the review screen would see them."""
    state = fb.State()
    defaults = dict(layout="us", locale="en_US.UTF-8", timezone="Europe/London", rtc_local=False,
                    hostname="portlin", username="sam", password="pw", has_desktop=True,
                    theme="Numix", icon_theme="Papirus-Dark", autologin=False,
                    sudo_password=True, swap=50)
    for key, value in {**defaults, **answers}.items():
        setattr(state, key, value)
    return state


class TestWizardScript:
    def test_it_parses(self):
        # A syntax error here is only discovered on a stranger's laptop, at the
        # exact moment the stick is supposed to be creating their account.
        ast.parse(WIZARD.read_text())

    def test_it_has_a_python3_shebang(self):
        assert WIZARD.read_text().startswith("#!/usr/bin/env python3")

    def test_it_imports_nothing_outside_the_standard_library(self):
        # The image has no pip and no venv. A third-party import would make the
        # wizard fail on every stick.
        tree = ast.parse(WIZARD.read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        allowed = {
            "__future__", "contextlib", "curses", "grp", "json", "locale", "os", "re",
            "signal", "subprocess", "sys", "textwrap", "time", "traceback", "uuid",
            "pathlib",
        }
        assert imported <= allowed, f"unexpected imports: {imported - allowed}"

    def test_it_removes_the_sentinel_only_after_applying_settings(self):
        source = WIZARD.read_text()
        apply_position = source.index("apply_account(username")
        sentinel_position = source.index("SENTINEL.unlink")
        assert apply_position < sentinel_position

    def test_cancelling_leaves_the_sentinel_in_place(self):
        # Otherwise a cancelled setup strands the user with no account and no
        # second chance, on a stick that boots straight to a login screen.
        source = WIZARD.read_text()
        cancel_handler = source[source.index("except Cancelled:"):source.index("except Exception:")]
        assert "unlink" not in cancel_handler

    def test_a_crash_leaves_the_sentinel_in_place(self):
        # Sliced between two markers unique to main(), because "return 0" occurs
        # in several helpers and anchoring on it silently produced an empty
        # string that trivially satisfied every assertion below.
        source = WIZARD.read_text()
        main_body = source[source.index("def main()"):]
        crash_handler = main_body[main_body.index("except Exception:"):main_body.index("finally:")]
        assert "unlink" not in crash_handler
        assert "log(detail, force=True)" in crash_handler

    def test_it_rebuilds_the_initramfs_after_a_keymap_change_on_encrypted_sticks(self):
        # The LUKS prompt lives in the initramfs and would otherwise stay on a US
        # layout forever, making a symbol-heavy passphrase impossible to type.
        source = WIZARD.read_text()
        assert "refresh_initramfs_for_keymap" in source
        assert "update-initramfs" in source

    def test_it_never_passes_a_passphrase_as_an_argument(self):
        # Run for real against a stand-in cryptsetup: the current passphrase
        # has to arrive on stdin and the new one through the extra descriptor,
        # and neither may appear anywhere in argv, which /proc shows to all.
        seen = {}

        class Proc:
            returncode = 0

            def __init__(self, argv, **kwargs):
                seen["argv"], seen["kwargs"] = argv, kwargs
                fd = int(argv[-1].rsplit("/", 1)[1])
                seen["fd_passed"] = fd in kwargs["pass_fds"]
                # What the child would inherit and keep open.
                self.held = os.dup(fd)

            def communicate(self, data):
                seen["stdin"] = data
                with os.fdopen(self.held) as handle:
                    seen["new"] = handle.read()
                return "", ""

        class FakeSubprocess:
            PIPE = subprocess.PIPE
            Popen = Proc

        namespace = {"os": os, "subprocess": FakeSubprocess, "log": lambda message: None}
        change = load_function(WIZARD, "change_luks_passphrase", namespace)
        assert change("/dev/sda4", "old secret", "new secret") is True
        argv = " ".join(seen["argv"])
        assert "old secret" not in argv and "new secret" not in argv
        assert seen["argv"][:4] == ["cryptsetup", "luksChangeKey", "--key-file", "-"]
        assert seen["stdin"] == "old secret"
        assert seen["new"] == "new secret"
        assert seen["fd_passed"]

    def test_console_commands_cannot_block_the_wizard(self):
        # plymouth quit blocks trying to reach a daemon that has already exited,
        # which hangs the wizard before it draws anything: a total, silent
        # failure to boot. Every one of these needs a timeout.
        source = WIZARD.read_text()
        body = source[source.index("def claim_console"):source.index("def log(")]
        assert "timeout=" in body
        assert "TimeoutExpired" in body
        # And none of them may be invoked directly, bypassing the guard.
        for command in ("plymouth", "chvt", "setterm"):
            assert f'subprocess.run(["{command}"' not in body

    def test_it_silences_all_three_console_writers(self):
        # Kernel printk, systemd status lines and plymouth each write to tty1
        # during boot and each needs its own silencer, or they draw straight
        # through the wizard's dialogs and it looks like a crash.
        source = WIZARD.read_text()
        assert "setterm" in source
        assert "signal.SIGRTMIN" in source
        assert "plymouth" in source

    def test_it_releases_plymouth_rather_than_killing_it(self):
        # The wizard needs the console, not plymouth's death. Killing the daemon
        # deadlocks plymouth-quit-wait and with it the whole boot.
        source = WIZARD.read_text()
        body = source[source.index("def claim_console"):source.index("def log(")]
        # Assert on the call, not on prose: earlier versions of this test matched
        # comments describing the behaviour being removed.
        assert 'attempt(["plymouth", "deactivate"])' in body
        assert 'attempt(["plymouth", "quit"])' not in body

    def test_it_always_hands_the_console_back(self):
        # Leaving the console permanently muted would be far worse than the
        # cosmetic problem being solved, so the restore must be in a finally.
        source = WIZARD.read_text()
        main_body = source[source.index("def main()"):]
        assert "finally:" in main_body
        restore = main_body[main_body.index("finally:"):]
        assert "claim_console(False)" in restore

    def test_expansion_grows_the_layers_outside_in(self):
        # Each layer can only grow into space the layer beneath has claimed, so
        # partition then LUKS mapping then filesystem is the only correct order.
        source = WIZARD.read_text()
        body = source[source.index("def apply_expand"):source.index("def finalise_encryption")]
        assert body.index("growpart") < body.index("cryptsetup") < body.index("resize2fs")

    def test_expansion_runs_before_the_rest_of_setup(self):
        # Otherwise the account and locale data land in the few gigabytes the
        # image shipped with, and get copied again when the filesystem grows.
        source = WIZARD.read_text()
        body = source[source.index("def apply_all("):source.index("def wizard()")]
        assert body.index("apply_expand") < body.index("apply_account(")

    def test_expansion_tolerates_growpart_reporting_no_change(self):
        # growpart exits non-zero with NOCHANGE when the partition already fills
        # the disk, which is a normal outcome, not a failure worth alarming over.
        source = WIZARD.read_text()
        assert "NOCHANGE" in source

    def test_expansion_counts_space_inside_the_partition_too(self):
        # An interrupted expansion grows the partition and stops, leaving the
        # filesystem small inside a full-size partition and zero free space
        # after it. Checking only the space after the partition would decide
        # there is nothing to do and never offer again.
        source = WIZARD.read_text()
        body = source[source.index("def expansion_offer"):source.index("def apply_expand")]
        assert "_unused_inside_partition" in body
        assert "_free_space_bytes" in body

    def test_expansion_is_skipped_when_there_is_nothing_to_claim(self):
        source = WIZARD.read_text()
        assert "1024**3" in source, "expected a floor below which expanding is pointless"

    def test_free_space_is_read_from_sysfs_not_parsed_from_a_command(self):
        # The previous version shelled out to partx with a malformed argument.
        # The command failed, the empty output parsed as zero free space, and
        # expansion was silently never offered -- no error, nothing in the log.
        source = WIZARD.read_text()
        body = source[source.index("def _free_space_bytes"):source.index("def _unused_inside_partition")]
        # The property that matters is that it runs no command at all, so there
        # is no output to misparse. Checking for the absence of "partx" would
        # only catch the docstring explaining why it is gone.
        assert "subprocess" not in body
        assert "/sys/class/block" in source

    def test_free_space_maths_matches_real_sysfs_values(self):
        # Numbers measured from an actual 8 GB portlin image on a loop device.
        source = WIZARD.read_text()
        namespace = {"Path": Path}
        exec(source[source.index("def _sectors"):source.index("def expansion_offer")], namespace)
        namespace["_sectors"] = lambda name, attr: {
            ("sda", "size"): 62914560,      # 30 GiB stick
            ("sda4", "start"): 3149824,
            ("sda4", "size"): 13627359,     # root from an 8 GB image
        }.get((name, attr), 0)
        exec(source[source.index("def _free_space_bytes"):source.index("def expansion_offer")], namespace)
        free = namespace["_free_space_bytes"]("/dev/sda", "/dev/sda4")
        assert 21 * 1024**3 < free < 23 * 1024**3, f"expected ~22 GiB, got {free}"

    def test_no_free_space_when_the_image_already_fills_the_disk(self):
        source = WIZARD.read_text()
        namespace = {"Path": Path}
        exec(source[source.index("def _sectors"):source.index("def expansion_offer")], namespace)
        namespace["_sectors"] = lambda name, attr: {
            ("loop0", "size"): 16777216,
            ("loop0p4", "start"): 3149824,
            ("loop0p4", "size"): 13627359,
        }.get((name, attr), 0)
        exec(source[source.index("def _free_space_bytes"):source.index("def expansion_offer")], namespace)
        assert namespace["_free_space_bytes"]("/dev/loop0", "/dev/loop0p4") == 0

    def test_a_skipped_expansion_says_why(self):
        # Silently vanishing is how this bug survived: the step simply never
        # appeared and left nothing behind to explain itself.
        source = WIZARD.read_text()
        body = source[source.index("def expansion_offer"):source.index("def apply_expand")]
        assert "log(" in body

    def test_the_backing_device_is_found_through_sysfs_slaves(self):
        # dm-crypt devices have no "device" link in sysfs, so lsblk -o PKNAME
        # returns an empty string for them. Every lookup built on it silently
        # produced nothing, and expansion was never offered on encrypted sticks.
        source = WIZARD.read_text()
        body = source[source.index("def _backing_partition"):source.index("def _parent_disk")]
        # Asserting on code, not prose. Three tests in this file have now failed
        # because their assertion matched a comment explaining the behaviour
        # being removed; the no-subprocess test below covers "lsblk is gone".
        assert 'slaves = node / "slaves"' in body

    def test_device_lookup_does_not_rely_on_udev_symlinks(self):
        # Without udev, cryptsetup creates a real device node at
        # /dev/mapper/<name> rather than a symlink to /dev/dm-N, so resolve()
        # returns the path unchanged and points at sysfs entries that do not
        # exist. The device number identifies it either way.
        source = WIZARD.read_text()
        body = source[source.index("def _sysfs_node"):source.index("def _parent_disk")]
        assert "/sys/dev/block/" in body
        assert "st_rdev" in body

    def test_nothing_in_device_discovery_parses_command_output(self):
        # Two separate bugs here came from misparsing a command: partx with a
        # malformed flag, and lsblk returning empty for dm devices. sysfs has
        # neither failure mode.
        source = WIZARD.read_text()
        body = source[source.index("def _backing_partition"):source.index("def _unused_inside_partition")]
        # _unused_inside_partition is excluded deliberately: filesystem size has no
        # sysfs equivalent, so dumpe2fs is the only way to ask.
        assert "subprocess" not in body

    def test_the_root_device_is_discovered_not_assumed(self):
        # The stick is a different device on every machine it is plugged into,
        # so anything hardcoded here is wrong by the second boot.
        source = WIZARD.read_text()
        body = source[source.index("def _root_devices"):source.index("def _free_space_bytes")]
        assert "findmnt" in body
        assert "lsblk" in body
        assert "/dev/sda" not in body

    def test_it_makes_its_console_the_visible_one(self):
        # TTYPath attaches the wizard to tty1; it does not put tty1 in front of
        # the user. Without an explicit switch the wizard draws onto a console
        # nobody is looking at and the machine appears to have hung mid-boot.
        assert "chvt" in WIZARD.read_text()

    def test_it_refuses_to_run_as_a_normal_user(self):
        assert "os.geteuid() != 0" in WIZARD.read_text()

    def test_it_filters_groups_against_the_ones_that_exist(self):
        # useradd fails outright on an unknown group, and the set differs between
        # Debian releases.
        source = WIZARD.read_text()
        assert "grp.getgrall()" in source

    def test_usernames_are_validated_against_a_pattern(self):
        source = WIZARD.read_text()
        assert "USERNAME_RE" in source
        pattern = re.search(r'USERNAME_RE = re\.compile\(r"(.+?)"\)', source).group(1)
        compiled = re.compile(pattern)
        assert compiled.match("alice")
        assert compiled.match("_svc")
        assert not compiled.match("Alice")
        assert not compiled.match("1alice")
        assert not compiled.match("has space")
        assert not compiled.match("")

    def test_hostnames_are_validated_against_a_pattern(self):
        source = WIZARD.read_text()
        pattern = re.search(r'HOSTNAME_RE = re\.compile\(r"(.+?)"\)', source).group(1)
        compiled = re.compile(pattern)
        assert compiled.match("portlin")
        assert compiled.match("my-stick-01")
        assert not compiled.match("-leading")
        assert not compiled.match("trailing-")
        assert not compiled.match("has space")

    def test_it_asks_the_packaged_tool_for_candidates_and_survives_its_absence(self):
        seen = []

        class Proc:
            returncode = 0
            stdout = json.dumps([{"kind": "stick", "path": "/dev/sdb4", "model": "SanDisk", "size": "57.3G"}])

        class FakeSubprocess:
            SubprocessError = Exception

            @staticmethod
            def run(argv, **kwargs):
                seen.append((argv, kwargs.get("input")))
                return Proc()

        class Exists:
            def __init__(self, path):
                self.path = path

            def exists(self):
                return self.path == "/usr/bin/portlin-migrate"

        namespace = {"Path": Exists, "subprocess": FakeSubprocess, "json": json,
                     "MIGRATE_TOOL": "/usr/bin/portlin-migrate"}
        candidates = load_function(WIZARD, "migration_candidates", namespace)
        assert candidates() == [{"kind": "stick", "path": "/dev/sdb4", "model": "SanDisk", "size": "57.3G"}]
        assert seen[0][0] == ["/usr/bin/portlin-migrate", "candidates", "--json"]
        # stdin is a pipe, as for every other command: tty1 is not to be handed out.
        assert seen[0][1] == ""

        namespace["MIGRATE_TOOL"] = "/usr/bin/absent"
        assert load_function(WIZARD, "migration_candidates", namespace)() == []

    def test_nonsense_from_the_tool_is_no_candidates(self):
        class Proc:
            returncode = 0
            stdout = '{"not": "a list"}'

        class FakeSubprocess:
            SubprocessError = Exception

            @staticmethod
            def run(argv, **kwargs):
                return Proc()

        class Exists:
            def __init__(self, path):
                pass

            def exists(self):
                return True

        namespace = {"Path": Exists, "subprocess": FakeSubprocess, "json": json,
                     "MIGRATE_TOOL": "/usr/bin/portlin-migrate"}
        assert load_function(WIZARD, "migration_candidates", namespace)() == []
        Proc.stdout = "garbage"
        assert load_function(WIZARD, "migration_candidates", namespace)() == []

    def test_the_migration_screen_comes_after_welcome_and_before_the_keyboard(self):
        steps = [key for key, _, _ in load_wizard().STEPS]
        assert steps.index("welcome") < steps.index("restore") < steps.index("keyboard")

    def test_the_copy_runs_right_after_the_account_exists(self):
        body = WIZARD.read_text()
        apply = body[body.index("def apply_all("):body.index("def wizard(")]
        assert apply.index("apply_account(") < apply.index("apply_migration()") < apply.index("apply_sudo_password(")

    def test_a_migrated_account_is_not_asked_for_a_password(self):
        body = WIZARD.read_text()
        step = body[body.index("def step_account("):body.index("def _suggest_username")]
        assert step.index("if state.account_plan:") < step.index("ui.form(")
        assert "state.password = None" in step
        apply = body[body.index("def apply_all("):body.index("def wizard(")]
        assert "if state.password is not None:" in apply

    def test_the_tools_source_is_released_on_every_exit(self):
        body = WIZARD.read_text()
        main = body[body.index("def main("):]
        finally_block = main[main.index("finally:"):]
        assert "close_migration()" in finally_block

    def test_a_plan_without_an_account_name_or_label_does_not_stop_setup(self):
        # The plan is the tool's output and the wizard is frozen: a key the
        # tool stops writing must fall through to the ordinary screens, not
        # raise KeyError inside setup and make it start over on every boot.
        body = WIZARD.read_text()
        assert 'account_plan["name"]' not in body and "account_plan['name']" not in body
        assert 'migration["label"]' not in body and "migration['label']" not in body
        assert "migration.get('label', 'the old drive')" in body
        # A plan naming an account the wizard's own screen would refuse is
        # treated as no account plan, so the account screen asks instead.
        step = body[body.index("def step_migration("):body.index("def apply_migration(")]
        assert "USERNAME_RE.fullmatch" in step

    def test_closing_the_tool_is_bounded_and_its_failure_is_swallowed(self, tmp_path):
        plan = tmp_path / "plan.json"
        plan.write_text("{}")
        seen = []

        class Timeout(Exception):
            pass

        class FakeSubprocess:
            SubprocessError = Timeout

            @staticmethod
            def run(argv, **kwargs):
                seen.append((argv, kwargs))
                raise Timeout()

        class Exists:
            def __init__(self, path):
                pass

            def exists(self):
                return True

        namespace = {"Path": Exists, "subprocess": FakeSubprocess, "MIGRATION_PLAN": plan,
                     "MIGRATE_TOOL": "/usr/bin/portlin-migrate"}
        load_function(WIZARD, "close_migration", namespace)()
        assert seen[0][0] == ["/usr/bin/portlin-migrate", "close"]
        assert seen[0][1].get("timeout") == 60
        assert not plan.exists()

    def test_the_wizard_never_imports_the_tools_module(self):
        # The wizard is frozen; the package moves. The subprocess boundary is
        # what lets them drift, and an import would quietly undo it.
        assert "from migrate import" not in WIZARD.read_text()
        assert "import migrate" not in WIZARD.read_text()


class TestEncryptOnFirstBoot:
    """The initramfs-side offer to encrypt an unencrypted stick."""

    HOOK = RESOURCES / "portlin-encrypt.hook"
    LOCAL_TOP = RESOURCES / "portlin-encrypt.local-top"

    def test_both_scripts_exist(self):
        assert self.HOOK.exists()
        assert self.LOCAL_TOP.exists()

    def test_they_answer_the_prereqs_probe(self):
        # initramfs-tools calls every script with "prereqs" first; one that does
        # not answer and exit is run at the wrong point in boot, or not at all.
        for script in (self.HOOK, self.LOCAL_TOP):
            body = script.read_text()
            assert "prereqs)" in body
            assert "exit 0" in body

    def test_local_top_does_not_wait_for_cryptroot(self):
        # cryptroot lists every other local-top script as its prereq so that it
        # runs last. Listing it back is a cycle that tsort reports on every
        # kernel install and resolves in whatever order it likes.
        assert 'PREREQ=""' in self.LOCAL_TOP.read_text()

    def test_encryption_only_runs_when_explicitly_asked(self):
        # The flag rides the kernel command line, so the initramfs does not have
        # to mount a filesystem just to find out whether to ask.
        assert "portlin.encrypt=ask" in self.LOCAL_TOP.read_text()
        assert "/proc/cmdline" in self.LOCAL_TOP.read_text()

    def test_it_waits_for_the_root_device_to_appear(self):
        # local-top runs before initramfs-tools waits for the root device, and a
        # USB stick takes a second or two to enumerate. A virtio disk in a VM
        # appears instantly, which is why this only ever failed on hardware.
        body = self.LOCAL_TOP.read_text()
        assert "while [" in body and "resolve_root" in body
        assert "sleep" in body

    def test_it_tries_every_form_the_root_parameter_can_take(self):
        body = self.LOCAL_TOP.read_text()
        for form in ("UUID=*)", "LABEL=*)", "/dev/*)"):
            assert form in body

    def test_it_falls_back_past_the_by_uuid_symlink(self):
        # Those symlinks are udev's work and may not exist yet at this point.
        body = self.LOCAL_TOP.read_text()
        assert "blkid -U" in body
        assert "resolve_device" in body

    def test_giving_up_is_bounded_and_says_so(self):
        body = self.LOCAL_TOP.read_text()
        assert "after 30s" in body

    def _already_luks(self) -> str:
        body = self.LOCAL_TOP.read_text()
        return body[body.index("if cryptsetup isLuks"):body.index("say \"\"\nsay \"===")]

    def test_it_refuses_to_reencrypt_an_existing_container(self):
        # Encrypting a LUKS device over again would destroy it. The branch for
        # one may only resume an encryption that is already under way.
        already = self._already_luks()
        assert "--encrypt" not in already
        assert "reencrypt --resume-only" in already

    def test_it_recovers_a_drive_encrypted_by_an_unfinished_setup(self):
        # Encrypted but not finalised means no crypttab exists yet, so nothing
        # else can unlock the root and the boot dies in an initramfs shell.
        # Cancelling a setup wizard must not brick the stick.
        already = self._already_luks()
        assert "setup did not finish" in already
        assert "cryptsetup open" in already
        assert "ROOT=/dev/mapper/portlin_root" in already

    def test_it_finishes_an_interrupted_encryption_before_opening(self):
        # After a crash mid-encryption cryptsetup open fails outright until the
        # metadata is repaired, and opening it half done would leave the rest
        # of the drive in plaintext for good.
        already = self._already_luks()
        assert "online-reencrypt" in already
        assert already.index("cryptsetup repair") < already.index("reencrypt --resume-only")
        assert already.index("reencrypt --resume-only") < already.index("cryptsetup open")

    def test_the_prompt_says_how_big_the_job_is(self):
        # Every block is rewritten, so a grown drive takes hours, not minutes.
        body = self.LOCAL_TOP.read_text()
        prompt = body[body.index("say \"  Portlin: encrypt this drive?\""):body.index("Encrypt this drive? [y/N]")]
        assert "SIZE_MIB" in prompt
        assert "format_minutes" in prompt
        assert "few minutes" not in body

    def test_declining_is_recorded_for_the_finaliser(self):
        body = self.LOCAL_TOP.read_text()
        decline = body[body.index("Encrypt this drive? [y/N]"):body.index("Continuing without encryption")]
        assert "encrypt-declined" in decline

    def test_every_failure_after_yes_stops_and_is_recorded(self):
        # The console line alone is covered by setup within a second.
        body = self.LOCAL_TOP.read_text()
        after_yes = body[body.index("Read the passphrase twice"):]
        assert 'say "Encryption failed' not in after_yes
        assert "Giving up on encryption" in after_yes
        fail = body[body.index("fail() {"):body.index("format_minutes() {")]
        assert "record_failure" in fail
        assert "read -r" in fail
        assert "encrypt-failed" in body[body.index("record_failure() {"):body.index("fail() {")]

    def test_a_failed_filesystem_check_stops_the_encryption(self):
        # Inside `if ! e2fsck`, $? is the negation's status and always 0, which
        # once let a failed check through to the shrink.
        body = self.LOCAL_TOP.read_text()
        assert "if ! e2fsck" not in body
        check = body[body.index("e2fsck -f -y"):body.index("resize2fs")]
        assert "status=$?" in check
        assert '"$status" -gt 1' in check

    def test_three_short_passphrases_do_not_get_through(self):
        # Matching but too short three times used to pass the final check.
        body = self.LOCAL_TOP.read_text()
        loop = body[body.index('chosen=""'):body.index("HEADER_BYTES=")]
        assert loop.index("Too short") < loop.index("chosen=1")
        assert '[ -z "$chosen" ]' in loop

    def test_it_makes_room_for_the_luks_header(self):
        # A header can only be added by shifting the filesystem forward, which is
        # exactly why this cannot be done on a mounted root.
        assert "--reduce-device-size" in self.LOCAL_TOP.read_text()

    def test_it_shrinks_the_filesystem_before_inserting_the_header(self):
        # The LUKS2 header goes at the front, so the filesystem ends up in a
        # smaller device. ext4 records its own size and does not notice, so
        # without shrinking first it believes it is larger than its container
        # and fsck drops the machine to an initramfs shell on the next boot.
        body = self.LOCAL_TOP.read_text()
        assert body.index("resize2fs") < body.index("cryptsetup reencrypt --encrypt")
        assert body.index("e2fsck") < body.index("resize2fs")

    def test_the_shrink_matches_the_space_the_header_takes(self):
        body = self.LOCAL_TOP.read_text()
        assert "HEADER_BYTES=33554432" in body
        assert "--reduce-device-size 32M" in body

    def test_a_failed_shrink_leaves_the_drive_bootable(self):
        # Aborting before the header is written means the plaintext filesystem
        # is untouched and still mounts.
        body = self.LOCAL_TOP.read_text()
        shrink = body[body.index("resize2fs"):body.index("cryptsetup reencrypt --encrypt")]
        assert "exit 0" in shrink

    def test_the_hook_ships_the_resize_tools(self):
        # resize2fs is never in a stock initramfs.
        body = self.HOOK.read_text()
        assert "resize2fs" in body
        assert "e2fsck" in body

    def test_it_caps_the_kdf_for_low_ram_machines(self):
        assert "--pbkdf-memory 262144" in self.LOCAL_TOP.read_text()

    def test_the_passphrase_is_never_an_argument(self):
        body = self.LOCAL_TOP.read_text()
        assert "--key-file -" in body
        assert "--key-file $" not in body

    def test_it_requires_the_passphrase_twice(self):
        # A typo here produces a stick nobody can ever open.
        body = self.LOCAL_TOP.read_text()
        assert "pass1" in body and "pass2" in body
        assert '"$pass1" != "$pass2"' in body

    def test_declining_leaves_the_drive_untouched(self):
        body = self.LOCAL_TOP.read_text()
        assert "Continuing without encryption" in body

    def test_a_failure_leaves_the_drive_bootable(self):
        # Reencryption failing must not strand the user; the plaintext
        # filesystem is still there and still boots.
        body = self.LOCAL_TOP.read_text()
        assert "continuing unencrypted" in body

    def test_it_redirects_the_rest_of_boot_at_the_unlocked_mapping(self):
        # initramfs-tools sources this script, so reassigning ROOT is what makes
        # the boot continue into the container rather than the raw partition.
        body = self.LOCAL_TOP.read_text()
        assert "ROOT=/dev/mapper/portlin_root" in body

    def test_the_hook_forces_cryptsetup_into_the_initramfs(self):
        # cryptsetup-initramfs only includes it when an encrypted volume already
        # exists -- and the one boot that needs it is the boot before any
        # encryption exists.
        assert "copy_exec" in self.HOOK.read_text()
        assert "cryptsetup" in self.HOOK.read_text()

    def test_the_wizard_only_reports_whether_finalisation_already_happened(self):
        # The work moved to portlin-finalise-encryption.service, which runs on
        # every boot and outlives the wizard disabling itself. The wizard now
        # only reads the breadcrumb it leaves, so it can tell the user.
        body = WIZARD.read_text()
        finalise = body[body.index("def finalise_encryption"):body.index("def _luks_device")]
        assert "/run/portlin/finalised" in finalise
        assert "crypttab" not in finalise

    def test_the_finaliser_makes_the_encryption_permanent(self):
        # The initramfs can unlock for one boot; crypttab, the rebuilt initramfs
        # and the dropped flag are what make it survive a reboot.
        body = FINALISE.read_text()
        assert "crypttab" in body
        assert "update-initramfs" in body
        assert "portlin.encrypt=ask" in body
        assert "update-grub" in body

    def test_the_finaliser_retires_a_declined_offer(self):
        # Otherwise every boot of an unencrypted stick asks again.
        body = FINALISE.read_text()
        assert "/run/portlin/encrypt-declined" in body
        unencrypted = body[body.index("def finalise"):body.index("crypttab = Path")]
        assert "DECLINED.exists()" in unencrypted
        assert "drop_offer()" in unencrypted

    def test_the_wizard_reports_a_failed_boot_time_encryption(self):
        body = WIZARD.read_text()
        assert 'ENCRYPT_FAILED = Path("/run/portlin/encrypt-failed")' in body
        for name in ("def apply_all", "def apply_upgrade"):
            start = body.index(name)
            assert "report_encryption_failure(state)" in body[start:body.index("\ndef ", start + 1)]

    def test_finalisation_keys_off_observable_state(self):
        # Not off a flag file that a crash could lose, leaving a stick encrypted
        # but unable to unlock itself.
        body = FINALISE.read_text()
        assert "findmnt" in body
        assert "/dev/mapper/" in body

    def test_the_device_lookup_helpers_have_not_drifted_from_the_wizard(self):
        # The finaliser carries its own copy of _sysfs_node and _backing_partition
        # rather than importing the wizard. A brief once respecified _sysfs_node
        # with the plain resolve()-based lookup that only works under udev, which
        # made finalisation silently fail on the exact boot it matters most: the
        # one right after the initramfs created the container, with no udev yet.
        # This pins the two copies together so they cannot drift apart again.
        wizard = WIZARD.read_text()
        finalise = FINALISE.read_text()

        def function_body(source: str, name: str) -> str:
            start = source.index(f"def {name}")
            end = source.index("\ndef ", start + 1)
            return source[start:end]

        for name in ("_sysfs_node", "_backing_partition"):
            assert function_body(wizard, name) == function_body(finalise, name), (
                f"{name} has drifted between the wizard and the finaliser"
            )


class TestNothingTheWizardRunsCanTakeTheConsole:
    """The wizard's children must never be able to prompt for themselves.

    systemd hands this wizard tty1 with StandardInput=tty-force, so a child that
    inherits stdin has a controlling terminal and can open /dev/tty and write
    straight over the wizard's screens. cryptsetup does exactly that: given a
    terminal it asks "Enter passphrase for /dev/sda4:" and waits, which on an
    encrypted stick means the keyring probe in _resize_mapping never returns to
    let the stashed passphrase be tried at all.
    """

    def test_a_child_command_gets_no_terminal_on_stdin(self):
        namespace = {"subprocess": subprocess, "log": lambda message: None}
        run = load_function(WIZARD, "run", namespace)

        primary, secondary = os.openpty()
        saved = os.dup(0)
        try:
            os.dup2(secondary, 0)
            assert os.isatty(0), "this test only means something on a terminal"
            result = run(
                ["sh", "-c", "test -t 0 && echo terminal || echo none"], check=False
            )
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            os.close(secondary)
            os.close(primary)

        assert result.stdout.strip() == "none", (
            "a command the wizard runs inherited the terminal and can prompt on it"
        )

    def test_the_keyring_probe_still_reports_failure_rather_than_hanging(self):
        # The fallbacks below it in _resize_mapping only run if the probe
        # returns, so it is given no way to wait for a human.
        namespace = {"subprocess": subprocess, "log": lambda message: None}
        run = load_function(WIZARD, "run", namespace)
        result = run(["sh", "-c", "read line || exit 3"], check=False)
        assert result.returncode == 3


class TestWizardConsumesTheStash:
    """How the wizard spends the passphrase the keyscript left in /run."""

    def test_the_stash_is_tried_before_the_user_is_asked(self):
        # The whole point: the passphrase was typed minutes ago at boot, so
        # asking again for the same drive is a prompt nobody should have to see.
        source = WIZARD.read_text()
        body = source[source.index("def _resize_mapping"):source.index("def finalise_encryption")]
        assert body.index("STASH") < body.index("ask_password")

    def test_the_stash_is_deleted_the_moment_it_is_used(self):
        # It is the plaintext passphrase. Its life should be the expansion and
        # not one second of the desktop session that follows.
        source = WIZARD.read_text()
        body = source[source.index("def _resize_mapping"):source.index("def finalise_encryption")]
        assert "unlink" in body

    def test_a_rejected_stash_still_falls_back_to_asking(self):
        # A stale stash -- the passphrase was changed, or the file was truncated
        # -- must degrade into the old prompt rather than failing the expansion.
        source = WIZARD.read_text()
        body = source[source.index("def _resize_mapping"):source.index("def finalise_encryption")]
        assert body.index("ask_password") > body.index("STASH")
        assert "for _ in range(3)" in body

    def test_the_keyscript_is_dropped_once_setup_is_done(self):
        # Left in place, every future boot would stash the passphrase in /run
        # with no wizard coming to delete it.
        source = WIZARD.read_text()
        assert "def drop_passphrase_stash" in source

    def test_the_keyscript_is_dropped_before_the_initramfs_is_rebuilt(self):
        # crypttab is copied into the initramfs at build time, so dropping the
        # option after the rebuild would leave the old initramfs still using it.
        source = WIZARD.read_text()
        body = source[source.index("def apply_all("):source.index("def wizard()")]
        assert body.index("drop_passphrase_stash(") < body.index("refresh_initramfs_for_keymap(")


class TestStashKeyscript:
    """The crypttab keyscript that carries the boot passphrase to the wizard.

    The volume key cannot be recovered after boot: cryptsetup hands it to the
    kernel as a logon key, whose payload userspace is never allowed to read
    back, and the keyring holding it belongs to an initramfs process that is
    gone by the time the wizard runs. Keeping the passphrase at unlock time is
    the only way the expansion can resize the mapping without asking again.
    """

    STASH = RESOURCES / "portlin-stash-passphrase"

    def test_it_exists(self):
        assert self.STASH.exists()

    def test_it_runs_under_the_initramfs_shell(self):
        # There is no bash and no python in the initramfs; busybox sh is all
        # there is, and a bash shebang here is an unbootable encrypted stick.
        assert self.STASH.read_text().startswith("#!/bin/sh")

    def test_the_passphrase_is_the_only_thing_on_stdout(self):
        # cryptroot runs this as `run_keyscript | unlock_mapping`, so stdout is
        # the key material itself. A stray echo becomes part of the passphrase
        # and the stick stops unlocking.
        body = self.STASH.read_text()
        printers = [
            line.strip()
            for line in body.splitlines()
            if re.match(r"\s*(echo|printf)\b", line) and ">&2" not in line
        ]
        assert len(printers) == 1, f"exactly one thing may reach stdout, found {printers}"
        assert "$pass" in printers[0] or "$PASS" in printers[0]

    def test_the_stash_never_leaves_tmpfs(self):
        # /run is tmpfs and is moved onto the real root at pivot, so the
        # passphrase reaches the wizard without ever being written to the stick.
        body = self.STASH.read_text()
        assert "/run/portlin" in body
        for durable in ("/var/", "/etc/", "/tmp/", "/root/"):
            assert durable not in body, f"the stash must not touch {durable}"

    def test_the_stash_is_unreadable_to_anyone_but_root(self):
        assert "umask 077" in self.STASH.read_text()

    def test_a_failed_stash_still_unlocks_the_disk(self):
        # The stash is an optimisation; the unlock is the whole system booting.
        # If /run is full or missing, this must still print the passphrase.
        body = self.STASH.read_text()
        directives = [
            line.strip() for line in body.splitlines() if not line.lstrip().startswith("#")
        ]
        assert not any(
            line.startswith("set -e") for line in directives
        ), "set -e would abort the unlock on a stash failure"
        assert "|| true" in body, "a failed stash must not be able to fail the unlock"
        # And the passphrase still reaches stdout after the stash is attempted,
        # which is the part the machine actually needs to boot.
        assert body.index("|| true") < body.rindex("printf")

    def test_it_prompts_with_the_same_tool_debian_uses(self):
        # askpass is what cryptroot itself calls, so it is the one prompt that
        # cooperates with plymouth and the initramfs console.
        assert "/lib/cryptsetup/askpass" in self.STASH.read_text()


class TestTheEncryptHookStashesWhatItAsked:
    """The boot that creates the container is the one boot the keyscript misses.

    crypttab is written by the finaliser, in userspace, minutes after this hook
    unlocks the drive -- so on the boot someone chooses encryption, this script
    is the only thing that ever sees the passphrase in the clear. It is also the
    boot on which the wizard always expands the stick, and growing the mapping
    needs a key. Without a stash from here the wizard asks for a passphrase
    typed a minute earlier at the same keyboard.
    """

    LOCAL_TOP = RESOURCES / "portlin-encrypt.local-top"
    STASH = "/run/portlin/luks-pass"

    def test_it_stashes_where_the_wizard_looks(self):
        assert self.STASH in self.LOCAL_TOP.read_text()
        assert f'STASH = Path("{self.STASH}")' in WIZARD.read_text()

    def test_a_drive_it_encrypts_hands_the_passphrase_on(self):
        assert 'stash_passphrase "$pass1"' in self.LOCAL_TOP.read_text()

    def test_a_drive_it_recovers_hands_the_passphrase_on(self):
        # An unfinished setup runs the wizard again, expansion and all, so this
        # path needs the stash for exactly the same reason.
        assert 'stash_passphrase "$recover"' in self.LOCAL_TOP.read_text()

    def test_nothing_is_stashed_before_the_container_is_open(self):
        # A passphrase stashed ahead of the unlock would survive a failed one
        # and describe a container this boot is not using.
        body = self.LOCAL_TOP.read_text()
        for call in ('stash_passphrase "$recover"', 'stash_passphrase "$pass1"'):
            opened = body.rindex("cryptsetup open --key-file -", 0, body.index(call))
            assert opened > 0, f"{call} does not follow an unlock"

    def test_a_failed_stash_cannot_fail_the_boot(self):
        # Same bargain the keyscript strikes: the stash saves the wizard one
        # prompt, and nothing about it is worth refusing to boot the machine.
        body = self.LOCAL_TOP.read_text()
        stash = body[body.index("stash_passphrase()"):body.index("# Resolve the root device")]
        assert "|| true" in stash

    def test_the_stash_is_unreadable_to_anyone_but_root(self):
        body = self.LOCAL_TOP.read_text()
        stash = body[body.index("stash_passphrase()"):body.index("# Resolve the root device")]
        assert "umask 077" in stash


class TestSystemdUnit:
    @pytest.fixture
    def unit(self) -> str:
        return UNIT.read_text()

    def test_it_is_gated_on_the_sentinel(self, unit):
        assert "ConditionPathExists=/var/lib/portlin/firstboot-pending" in unit

    def test_it_runs_before_the_display_manager(self, unit):
        # LightDM must wait, or the greeter appears with no accounts to offer.
        assert "Before=display-manager.service" in unit

    def test_it_owns_tty1(self, unit):
        assert "TTYPath=/dev/tty1" in unit
        assert "Conflicts=getty@tty1.service" in unit

    def test_it_gets_a_real_terminal_for_input(self, unit):
        assert "StandardInput=tty-force" in unit

    def test_it_does_not_time_out_while_someone_is_typing(self, unit):
        assert "TimeoutStartSec=infinity" in unit

    def test_it_is_a_oneshot_that_stays_active(self, unit):
        assert "Type=oneshot" in unit
        assert "RemainAfterExit=yes" in unit

    def test_the_unit_switches_the_visible_console_to_tty1(self, unit):
        assert "chvt 1" in unit, "the wizard must be on the console the user sees"

    def test_the_unit_does_not_order_against_plymouth_quit_wait(self, unit):
        # plymouth-quit-wait waits for plymouth to die; plymouth dies when the
        # display manager starts; the display manager waits for this unit.
        # Ordering after it closes that loop and the boot never completes.
        assert "After=plymouth-quit-wait" not in unit
        assert "ExecStartPre=-/usr/bin/plymouth" not in unit

    def test_console_setup_failures_do_not_abort_setup(self, unit):
        # Both are prefixed with '-' so a machine without plymouth or kbd still
        # gets a working wizard.
        for line in unit.splitlines():
            if "ExecStartPre" in line:
                assert "=-" in line, f"should tolerate failure: {line}"

    def test_it_is_installable(self, unit):
        assert "WantedBy=multi-user.target" in unit


class TestFinaliserSystemdUnit:
    """Pins the finaliser unit's directives the same way TestSystemdUnit pins
    the wizard's. This unit is frozen tier: written once by ``write`` and never
    updatable, so a wrong directive here can never be fixed on a deployed
    stick, and has to be caught before it ships.
    """

    @pytest.fixture
    def unit(self) -> str:
        return FINALISE_UNIT.read_text()

    def test_it_accepts_the_finalised_exit_code_as_success(self, unit):
        # The script exits 10, not 0, when it actually finalised an encryption
        # (see FINALISED in portlin-finalise-encryption); without this, systemd
        # would treat every finalisation as a unit failure.
        assert "SuccessExitStatus=0 10" in unit

    def test_it_runs_before_the_wizard_and_the_display_manager(self, unit):
        # Both must see the finished crypttab: the wizard, so it can report
        # that finalisation happened, and the display manager, because a stick
        # finalised on a boot after setup has no wizard left to order against.
        assert "Before=portlin-firstboot.service display-manager.service" in unit

    def test_it_is_gated_on_the_stick_being_a_portlin_stick(self, unit):
        # /etc/portlin-release exists on every stick portlin wrote and on
        # nothing else, so this never runs on an unrelated system.
        assert "ConditionPathExists=/etc/portlin-release" in unit

    def test_it_is_a_oneshot_that_does_not_stay_active(self, unit):
        # RemainAfterExit=no (not yes, unlike the wizard): this runs on every
        # boot and must be free to run again, not treated as already started.
        assert "Type=oneshot" in unit
        assert "RemainAfterExit=no" in unit

    def test_it_is_installable(self, unit):
        assert "WantedBy=multi-user.target" in unit


class TestFinaliserBreadcrumbContract:
    """The finaliser and the wizard agree on nothing but a path and an exit
    code -- if either side's copy of BREADCRUMB or FINALISED drifts, the
    wizard silently stops reporting that finalisation happened, with no test
    failure anywhere else to catch it.
    """

    def test_the_breadcrumb_path_matches_between_finaliser_and_wizard(self):
        finalise_body = FINALISE.read_text()
        wizard_finalise_encryption = WIZARD.read_text()
        wizard_finalise_encryption = wizard_finalise_encryption[
            wizard_finalise_encryption.index("def finalise_encryption"):
            wizard_finalise_encryption.index("def _luks_device")
        ]
        assert "BREADCRUMB = Path(\"/run/portlin/finalised\")" in finalise_body
        assert "/run/portlin/finalised" in wizard_finalise_encryption

    def test_main_only_returns_the_finalised_code_when_it_touched_the_breadcrumb(self):
        # Read rather than executed: the script needs root and real crypttab
        # and cryptsetup state to run for real, which belongs to the harness
        # (scripts/test-encrypt-hook.py), not a unit test. This instead pins
        # the two statements that make the contract hold: main() returns
        # FINALISED only on the line right after it touches BREADCRUMB.
        body = FINALISE.read_text()
        main_body = body[body.index("def main"):]
        assert "BREADCRUMB.touch()" in main_body
        assert re.search(r"BREADCRUMB\.touch\(\)\s*\n\s*return FINALISED", main_body)


class TestFinaliserRetiresADeclinedOffer:
    """A no at the boot prompt takes portlin.encrypt=ask off the boot line."""

    def _finaliser(self, tmp_path, monkeypatch, *, root: str, declined: bool):
        import importlib.machinery
        import importlib.util
        import types

        loader = importlib.machinery.SourceFileLoader("portlin_finalise", str(FINALISE))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("portlin_finalise", loader))
        loader.exec_module(module)

        grub = tmp_path / "grub"
        grub.write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet portlin.encrypt=ask"\n')
        flag = tmp_path / "encrypt-declined"
        if declined:
            flag.touch()
        monkeypatch.setattr(module, "DEFAULT_GRUB", grub)
        monkeypatch.setattr(module, "DECLINED", flag)
        monkeypatch.setattr(module, "LOG", tmp_path / "log")
        ran: list[list[str]] = []

        def fake_run(argv, **kwargs):
            ran.append(argv)
            return types.SimpleNamespace(returncode=0, stdout=f"{root}\n" if argv[0] == "findmnt" else "", stderr="")

        monkeypatch.setattr(module.subprocess, "run", fake_run)
        return module, grub, ran

    def test_a_declined_plain_stick_loses_the_offer(self, tmp_path, monkeypatch):
        module, grub, ran = self._finaliser(tmp_path, monkeypatch, root="/dev/sda4", declined=True)
        assert module.main() == 0
        assert "portlin.encrypt=ask" not in grub.read_text()
        assert ["update-grub"] in ran

    def test_a_plain_stick_that_was_not_asked_keeps_it(self, tmp_path, monkeypatch):
        # A failed attempt, or a boot where the drive never appeared: the
        # offer stays so the next boot can try again.
        module, grub, ran = self._finaliser(tmp_path, monkeypatch, root="/dev/sda4", declined=False)
        assert module.main() == 0
        assert "portlin.encrypt=ask" in grub.read_text()
        assert ["update-grub"] not in ran


class TestKeyringUnderAutologin:
    """Autologin and an encrypted login keyring cannot both be had.

    LightDM authenticates autologin sessions through the lightdm-autologin PAM
    service, which satisfies auth with pam_permit rather than including
    common-auth. That substitution is what lets a session start with nothing
    typed, and it is also why pam_gnome_keyring never sees a password to unlock
    the login keyring with. The daemon still starts, so every libsecret client
    meets a locked keyring and asks for the login password instead.
    """

    @pytest.fixture
    def source(self):
        return WIZARD.read_text()

    def test_the_keyring_is_only_unlocked_when_the_stick_is_encrypted(self, source):
        # The whole trade is that LUKS takes over the job the keyring password
        # was doing. Without LUKS there is no such handover, and a passwordless
        # keyring would leave saved passwords readable to whoever finds the
        # stick -- on a device whose entire purpose is being carried around.
        applying = source[source.index("def apply_login"):source.index("def apply_upgrade")]
        assert "apply_keyring_autounlock(" in applying, "nothing opens the keyring at all"
        guard = applying[:applying.index("apply_keyring_autounlock(")]
        assert "encrypted" in guard, "the keyring must not be opened up on an unencrypted stick"
        assert "autologin" in guard, "a password login unlocks the keyring by itself"

    def test_the_keyring_password_is_never_an_argument(self, source):
        # Same rule the LUKS passphrase already follows: anything in argv is
        # readable from /proc by every user on the machine.
        body = source[source.index("def apply_keyring_autounlock"):source.index("def refresh_initramfs_for_keymap")]
        daemon_call = next(l for l in body.splitlines() if "GNOME_KEYRING_DAEMON" in l and "run(" in l or "--login" in l)
        assert "--password" not in body and "-p " not in daemon_call
        assert "stdin=" in body, "the password must go in on stdin, empty"

    def test_an_unencrypted_stick_says_what_autologin_costs(self, source):
        # This bug was invisible: autologin was offered, accepted, and the
        # consequence only showed up days later as browsers nagging for a
        # password the user had never knowingly set.
        body = source[source.index("def _autologin_help"):source.index("def _sudo_help")]
        assert "encrypted" in body, "the warning has to know whether LUKS is there"
        assert "keyring" in body.lower(), "the cost has to be named where the choice is made"

    def test_it_creates_the_keyring_by_the_same_route_pam_uses(self, tmp_path):
        # Writing gnome-keyring's on-disk format by hand would mean this script
        # implementing key derivation. --login is the entry point PAM itself
        # feeds, so an empty stdin produces exactly the keyring wanted.
        source = WIZARD.read_text()
        home = tmp_path / "home" / "ada"
        keyring = home / ".local/share/keyrings/login.keyring"
        daemon = tmp_path / "gnome-keyring-daemon"
        daemon.write_text("")
        calls: list = []

        def fake_run(argv, *, check=True, stdin=None):
            calls.append((argv, stdin))
            if "--login" in argv:
                keyring.parent.mkdir(parents=True, exist_ok=True)
                keyring.write_bytes(b"GnomeKeyring\n\r\0\n")
            return None

        class _os:
            class path:
                expanduser = staticmethod(lambda p: str(home))

        namespace = {
            "Path": Path, "os": _os, "run": fake_run, "log": lambda *a: None,
            "GNOME_KEYRING_DAEMON": str(daemon),
        }
        exec(source[source.index("def apply_keyring_autounlock"):source.index("def refresh_initramfs_for_keymap")], namespace)

        assert namespace["apply_keyring_autounlock"]("ada") is True
        argv, stdin = calls[0]
        assert "--login" in argv, f"expected the --login entry point, got {argv}"
        assert stdin == "", "an empty password is what makes the keyring self-unlocking"
        assert "ada" in argv, "the keyring belongs to the user, not to root"

    def test_it_reports_failure_rather_than_pretending(self, tmp_path):
        # A silent failure here hands back exactly the symptom being fixed.
        source = WIZARD.read_text()
        home = tmp_path / "home" / "ada"
        daemon = tmp_path / "gnome-keyring-daemon"
        daemon.write_text("")

        class _os:
            class path:
                expanduser = staticmethod(lambda p: str(home))

        namespace = {
            "Path": Path, "os": _os, "run": lambda *a, **k: None, "log": lambda *a: None,
            "GNOME_KEYRING_DAEMON": str(daemon),
        }
        exec(source[source.index("def apply_keyring_autounlock"):source.index("def refresh_initramfs_for_keymap")], namespace)
        assert namespace["apply_keyring_autounlock"]("ada") is False

    def test_a_stick_with_no_keyring_at_all_is_not_a_failure(self, tmp_path):
        # --minimal builds have no gnome-keyring, so nothing can prompt and
        # there is nothing to fix. That is not the same as the fix failing.
        source = WIZARD.read_text()

        class _os:
            class path:
                expanduser = staticmethod(lambda p: str(tmp_path / "home" / "ada"))

        namespace = {
            "Path": Path, "os": _os, "run": lambda *a, **k: None, "log": lambda *a: None,
            "GNOME_KEYRING_DAEMON": str(tmp_path / "absent"),
        }
        exec(source[source.index("def apply_keyring_autounlock"):source.index("def refresh_initramfs_for_keymap")], namespace)
        assert namespace["apply_keyring_autounlock"]("ada") is True


class TestPassphraseOwnership:
    """Who chose the passphrase decides whether the wizard offers to change it.

    A stick written with --encrypt got its passphrase from whoever built it, and
    the person now holding it has every reason to replace it. A stick encrypted
    by the initramfs got its passphrase from that same person, minutes earlier,
    in this very boot -- offering to change it tells them their own choice
    belonged to a stranger.
    """

    def _encrypted_at_boot(self, crypttab: Path):
        # The marker comes out of the wizard rather than being restated here: a
        # copy in the test would keep passing after someone edited the real one,
        # which is the drift TestCrypttabMarkerContract exists to catch.
        source = WIZARD.read_text()
        namespace = {
            "Path": Path,
            "CRYPTTAB": crypttab,
            "CRYPTTAB_BOOT_MARKER": module_constant(WIZARD, "CRYPTTAB_BOOT_MARKER"),
        }
        exec(
            source[
                source.index("def _encrypted_at_boot"):
                source.index("def step_security")
            ],
            namespace,
        )
        return namespace["_encrypted_at_boot"]()

    def test_a_crypttab_written_by_the_finaliser_means_the_user_owns_the_key(self, tmp_path):
        crypttab = tmp_path / "crypttab"
        crypttab.write_text(
            "# Generated by portlin after boot-time encryption.\n"
            "portlin_root\tUUID=1234\tnone\tluks\n"
        )
        assert self._encrypted_at_boot(crypttab) is True

    def test_a_crypttab_written_at_write_time_means_the_builder_owns_the_key(self, tmp_path):
        from portlin import templates

        crypttab = tmp_path / "crypttab"
        crypttab.write_text(templates.render_crypttab(luks_uuid="1234"))
        assert self._encrypted_at_boot(crypttab) is False

    def test_no_crypttab_at_all_is_not_a_boot_time_encryption(self, tmp_path):
        assert self._encrypted_at_boot(tmp_path / "absent") is False

    def test_the_offer_is_not_made_when_the_user_chose_the_passphrase_this_boot(self):
        # The whole point: no row offering to replace a passphrase the person
        # typed into the initramfs minutes ago.
        fb = load_wizard()
        fb._encrypted_at_boot = lambda: True
        rows = security_rows(fb, luks="/dev/sda3")
        assert "change_passphrase" not in rows

    def test_the_offer_is_made_on_a_stick_someone_else_encrypted(self):
        fb = load_wizard()
        fb._encrypted_at_boot = lambda: False
        rows = security_rows(fb, luks="/dev/sda3")
        assert rows["change_passphrase"].value is True

    def test_an_unencrypted_stick_is_never_offered_one(self):
        fb = load_wizard()
        fb._encrypted_at_boot = lambda: False
        assert "change_passphrase" not in security_rows(fb, luks=None)


class _Refuse:
    """A subprocess stand-in that fails the test if anything is run through it."""

    def run(self, *args, **kwargs):
        raise AssertionError(f"nothing should have been run, got {args}")


class TestCrypttabMarkerContract:
    """The wizard recognises a boot-time encryption only by the comment the
    finaliser writes into crypttab. Two files, one string: if either side edits
    its copy, the wizard goes back to telling people a stranger picked their
    passphrase, and nothing else fails.
    """

    def test_the_wizard_looks_for_what_the_finaliser_writes(self):
        needle = module_constant(WIZARD, "CRYPTTAB_BOOT_MARKER")
        header = module_constant(FINALISE, "CRYPTTAB_HEADER")
        assert needle in header

    def test_the_finaliser_writes_its_header_rather_than_a_literal(self):
        body = FINALISE.read_text()
        assert "CRYPTTAB_HEADER" in body[body.index("def finalise"):]


class TestThemePicker:
    """The wizard offers a theme, and the image ships the one it defaults to.

    Three copies of the same fact have to agree: the package set that installs
    the themes, the picker that offers them, and the config files the image
    boots with. Nothing fails loudly when they drift -- the stick just offers a
    theme it cannot apply, or applies one nobody chose -- so the agreement is
    asserted here rather than discovered on a stranger's laptop.
    """

    THEME_RESOURCES = Path(__file__).parent.parent / "portlin" / "resources" / "runtime" / "theme"
    NAMES_A_THEME = (
        "xsettings.xml",
        "xfwm4.xml",
        "gtk-3.0-settings.ini",
        "50-portlin.conf",
    )

    def test_it_offers_every_theme_the_image_installs(self):
        offered = {name for name, _ in module_constant(WIZARD, "THEMES")}
        assert offered == set(packages.THEME_PACKAGES)

    def test_it_offers_the_shipped_default_first(self):
        # The settings row starts on the first entry, so the order is the default.
        assert module_constant(WIZARD, "THEMES")[0][0] == packages.DEFAULT_THEME

    @pytest.mark.parametrize("filename", NAMES_A_THEME)
    def test_the_shipped_files_all_name_the_default(self, filename):
        body = (self.THEME_RESOURCES / filename).read_text()
        assert packages.DEFAULT_THEME in body

    def test_it_rewrites_every_shipped_file_that_names_a_theme(self):
        # A theme applied to three of the four files is worse than none: the
        # greeter or the window borders keep the old one and the desktop looks
        # broken rather than unchanged. Both sides are derived rather than
        # listed, so a fifth file that starts naming a theme fails this until
        # the wizard learns to rewrite it too.
        shipped = {
            f"/{destination}"
            for destination, source in package.THEME_FILES.items()
            if _names(
                (self.THEME_RESOURCES / source).read_text(), packages.DEFAULT_THEME
            )
        }
        assert set(module_constant(WIZARD, "THEME_TARGETS")) == shipped

    def test_applying_a_theme_leaves_the_icon_theme_alone(self):
        # The picker changes the widget theme. Three of these files carry a
        # second theme key beside it -- the icon theme -- and in two of them the
        # widget key is a literal substring of the icon one: theme-name= sits
        # inside icon-theme-name=, ThemeName inside IconThemeName. What keeps
        # them apart is the anchoring in the wizard's own patterns, so a pattern
        # that loses its anchor or is aimed at the wrong key silently rewrites
        # the icon theme instead and takes every icon off the desktop.
        #
        # Run against the real patterns and the real shipped files, because
        # the hazard is precisely that the two drift apart.
        targets = module_constant(WIZARD, "THEME_TARGETS")
        chosen = "Blackbird"
        assert chosen in packages.THEME_PACKAGES
        for destination, (pattern, replacement) in targets.items():
            body = (
                self.THEME_RESOURCES
                / package.THEME_FILES[destination.lstrip("/")]
            ).read_text()
            rewritten = re.sub(
                pattern, replacement.format(theme=chosen), body, count=1
            )
            assert chosen in rewritten, destination
            assert _count(rewritten, packages.DEFAULT_ICON_THEME) == _count(
                body, packages.DEFAULT_ICON_THEME
            ), destination

    def test_the_wizard_asks_and_applies(self):
        source = WIZARD.read_text()
        step = source[source.index("def step_appearance("):source.index("def hardware_scan(")]
        assert 'Row("theme"' in step
        assert "apply_theme(" in source[source.index("def apply_all("):source.index("def wizard(")]

    def test_it_skips_the_picker_on_a_stick_with_no_desktop(self):
        # --minimal installs no portlin-desktop, so not one of these files
        # exists. Offering a theme there chooses an appearance for a desktop
        # that was deliberately left out.
        source = WIZARD.read_text()
        body = source[source.index("def wizard("):source.index("def main(")]
        assert "_desktop_installed()" in body

    def test_the_summary_shows_the_chosen_theme(self):
        fb = load_wizard()
        state = summary_state(fb, theme="Blackbird")
        assert "Blackbird" in dict((k, v) for k, _, v in fb.summary_groups(state))["appearance"]


class TestIconThemePicker:
    """The same three-way agreement as the widget theme, one file wider.

    The icon set is chosen the same way and for the same reason, but it has an
    extra failure mode: gtk-4.0/settings.ini names an icon theme and no widget
    theme, so the two target sets are genuinely different and neither can be
    derived from the other. Both are therefore derived from the shipped files
    here, so a file that starts or stops naming one fails this rather than
    being quietly skipped by a hand-maintained list.
    """

    THEME_RESOURCES = Path(__file__).parent.parent / "portlin" / "resources" / "runtime" / "theme"

    def test_it_offers_every_icon_theme_the_image_installs(self):
        offered = {name for name, _ in module_constant(WIZARD, "ICON_THEMES")}
        assert offered == set(packages.ICON_THEME_PACKAGES)

    def test_it_offers_the_shipped_default_first(self):
        # The settings row starts on the first entry, so the order is the default.
        offered = module_constant(WIZARD, "ICON_THEMES")
        assert offered[0][0] == packages.DEFAULT_ICON_THEME

    def test_it_rewrites_every_shipped_file_that_names_an_icon_theme(self):
        # Both sides derived. gtk-4.0/settings.ini is the one this catches that
        # a copy of the widget theme's list would miss.
        shipped = {
            f"/{destination}"
            for destination, source in package.THEME_FILES.items()
            if _names(
                (self.THEME_RESOURCES / source).read_text(), packages.DEFAULT_ICON_THEME
            )
        }
        assert set(module_constant(WIZARD, "ICON_THEME_TARGETS")) == shipped

    def test_the_two_target_sets_are_not_the_same(self):
        # If they ever became identical, merging them would look like an
        # obvious cleanup, and the merge is what the substring collision
        # between theme-name= and icon-theme-name= makes impossible.
        assert module_constant(WIZARD, "THEME_TARGETS") != module_constant(
            WIZARD, "ICON_THEME_TARGETS"
        )

    def test_applying_an_icon_theme_leaves_the_widget_theme_alone(self):
        # The mirror of the widget theme's test, and the direction that is
        # easier to get wrong: icon-theme-name= contains theme-name=, so a
        # pattern anchored on the shorter key matches inside the longer one.
        targets = module_constant(WIZARD, "ICON_THEME_TARGETS")
        chosen = "Papirus"
        assert chosen in packages.ICON_THEME_PACKAGES
        for destination, (pattern, replacement) in targets.items():
            body = (
                self.THEME_RESOURCES
                / package.THEME_FILES[destination.lstrip("/")]
            ).read_text()
            rewritten = re.sub(pattern, replacement.format(theme=chosen), body, count=1)
            assert chosen in rewritten, destination
            assert _count(rewritten, packages.DEFAULT_THEME) == _count(
                body, packages.DEFAULT_THEME
            ), destination

    def test_both_rewrites_compose_on_the_same_file(self):
        # Three files are rewritten twice at first boot, once by each picker.
        # Nothing else in the suite runs them in sequence, so nothing else would
        # notice a pattern that is correctly anchored on a pristine file and
        # matches the wrong key once the other picker has been through it.
        widget = module_constant(WIZARD, "THEME_TARGETS")
        icons = module_constant(WIZARD, "ICON_THEME_TARGETS")
        theme, icon_theme = "Blackbird", "Papirus"
        for destination in set(widget) & set(icons):
            body = (
                self.THEME_RESOURCES
                / package.THEME_FILES[destination.lstrip("/")]
            ).read_text()
            pattern, replacement = widget[destination]
            body = re.sub(pattern, replacement.format(theme=theme), body, count=1)
            pattern, replacement = icons[destination]
            body = re.sub(pattern, replacement.format(theme=icon_theme), body, count=1)
            assert theme in body, destination
            assert icon_theme in body, destination
            assert not _names(body, packages.DEFAULT_THEME), destination
            assert not _names(body, packages.DEFAULT_ICON_THEME), destination

    def test_it_refuses_a_set_the_image_did_not_install(self):
        # First boot has no network. A name that is not on the disk cannot be
        # fetched, and writing it produces a desktop with no icons at all --
        # much worse than keeping the shipped default.
        source = WIZARD.read_text()
        start = source.index("def apply_icon_theme")
        apply = source[start:source.index("\ndef ", start + 1)]
        assert "index.theme" in apply
        assert "is not installed" in apply
        # Before the loop that writes, not after it: a check that ran last would
        # leave three files rewritten and raise about the fourth.
        assert apply.index("is not installed") < apply.index("write_text")

    def test_the_wizard_asks_and_applies(self):
        source = WIZARD.read_text()
        step = source[source.index("def step_appearance("):source.index("def hardware_scan(")]
        assert 'Row("icon_theme"' in step
        assert "apply_icon_theme(" in source[source.index("def apply_all("):source.index("def wizard(")]

    def test_it_skips_the_picker_on_a_stick_with_no_desktop(self):
        fb = load_wizard()
        state = fb.State()
        state.has_desktop = False
        assert fb.step_appearance(state) is False

    def test_the_summary_shows_the_chosen_set(self):
        fb = load_wizard()
        state = summary_state(fb, icon_theme="Adwaita")
        assert "Adwaita" in dict((k, v) for k, _, v in fb.summary_groups(state))["appearance"]


class TestSudoPasswordChoice:
    """Whether sudo asks the new account for a password is the user's call.

    A stick is carried, lent and left plugged in, so the cost of waiving the
    prompt is higher here than on a laptop that lives on a desk. The wizard
    therefore asks rather than assumes, defaults to asking for a password, and
    writes the waiver in a form that cannot lock the only privileged account
    out of its own machine.
    """

    @pytest.fixture
    def source(self):
        return WIZARD.read_text()

    @pytest.fixture
    def step(self, source):
        return source[source.index("def _sudo_help"):source.index("def _found_help")]

    @pytest.fixture
    def apply(self, source):
        start = source.index("def apply_sudo_password")
        return source[start:source.index("\ndef ", start + 1)]

    def test_the_wizard_asks(self):
        assert "sudo_password" in security_rows(load_wizard())

    def test_requiring_a_password_is_the_default(self):
        # The safe answer is the one a hurried person gets by pressing Enter.
        assert security_rows(load_wizard())["sudo_password"].value is True

    def test_a_migrated_waiver_is_carried_over(self):
        fb = load_wizard()
        rows = security_rows(fb, account_plan={"name": "sam", "sudo_nopasswd": True})
        assert rows["sudo_password"].value is False

    def test_the_warning_names_what_is_given_up(self, step):
        assert "root" in step, "the prompt must say what a waived password buys an attacker"

    def test_it_warns_harder_when_nothing_else_guards_the_boot(self, step):
        # Unencrypted plus autologin means cold boot to root with no secret
        # anywhere on the path -- a different proposition from the same answer
        # on a stick that asks for a LUKS passphrase first.
        assert "autologin" in step and "encrypted" in step

    def test_privilege_is_only_granted_once_the_account_exists(self, source):
        applying = source[source.index("def apply_all("):source.index("SENTINEL.unlink")]
        assert applying.index("apply_account(") < applying.index("apply_sudo_password(")

    def test_the_rule_names_the_account_and_not_a_group(self, source):
        # '%sudo ALL=(ALL) NOPASSWD: ALL' would waive the prompt for every
        # administrator the stick ever grows, not the one who asked for it.
        rule = module_constant(WIZARD, "SUDOERS_NOPASSWD_RULE")
        assert rule.startswith("{username}") and "NOPASSWD" in rule

    def test_the_drop_in_name_carries_no_dot(self, source):
        # sudo silently ignores files in sudoers.d whose names contain a dot,
        # so a dotted name here would look installed and do nothing.
        dropin = re.search(r'SUDOERS_DROPIN = Path\("([^"]+)"\)', source).group(1)
        assert "." not in PurePosixPath(dropin).name

    def test_the_drop_in_is_checked_before_it_takes_effect(self, apply):
        # A malformed file in sudoers.d disables sudo outright, and root is
        # locked on this image: the stick would have no path to privilege left.
        assert "visudo" in apply, "nothing validates the rule before installing it"
        assert apply.index("visudo") < apply.index(".replace("), \
            "the rule must be judged while it is still inert"

    def test_the_drop_in_is_not_writable_by_its_own_user(self, apply):
        # sudo refuses to read a group- or world-writable sudoers file, so the
        # mode is part of the rule working at all, not only of it being safe.
        assert "0o440" in apply

    def test_requiring_a_password_removes_any_waiver(self, apply):
        # Re-running setup must be able to take the waiver back.
        assert "unlink" in apply

    def test_the_summary_says_which_was_chosen(self):
        fb = load_wizard()
        for required, words in ((True, "asks for a password"), (False, "never asks")):
            groups = dict((k, v) for k, _, v in fb.summary_groups(summary_state(fb, sudo_password=required)))
            assert f"sudo {words}" in groups["security"]


class TestPreseed:
    def slot(self, tmp_path, fb, preseed):
        path = tmp_path / "setup.json"
        data = json.dumps({"portlin_slot": "setup-v1", "build": {"version": "1"}, "preseed": preseed}).encode()
        path.write_bytes(data + b" " * (fb.SETUP_SLOT_SIZE - 1 - len(data)) + b"\n")
        return path

    def test_answers_from_the_installer_become_the_defaults(self, tmp_path):
        fb = load_wizard()
        state = fb.State()
        fb.load_preseed(state, self.slot(tmp_path, fb, {"hostname": "box", "username": "sam", "keyboard": "gb"}))
        assert (state.hostname, state.username, state.layout) == ("box", "sam", "gb")

    def test_invalid_names_are_left_for_the_wizard_to_ask(self, tmp_path):
        fb = load_wizard()
        state = fb.State()
        fb.load_preseed(state, self.slot(tmp_path, fb, {"hostname": "-bad-", "username": "Root"}))
        assert (state.hostname, state.username) == ("", "")

    def test_clearing_drops_the_answers_and_keeps_size_and_build(self, tmp_path):
        fb = load_wizard()
        path = self.slot(tmp_path, fb, {"wifi_password": "secret123"})
        fb.clear_preseed(path)
        assert path.stat().st_size == fb.SETUP_SLOT_SIZE
        assert b"secret123" not in path.read_bytes()
        assert fb.read_setup_slot(path)["build"] == {"version": "1"}
