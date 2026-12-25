#!/usr/bin/env python3
"""GTK 4 / libadwaita front-end for the new ``android`` command-line tool.

The old ``sdkmanager`` is deprecated; Google's ``android`` CLI installs SDK
packages, records license acceptance itself and keeps the package metadata.
This app wraps it instead of reimplementing the repository client.

Usage:
    ./android_sdk_gui.py                  # detect the SDK and the CLI
    ./android_sdk_gui.py --sdk ~/Android/Sdk
    ./android_sdk_gui.py --cli /path/to/android
    ./android_sdk_gui.py --self-test      # parser checks, no GTK needed

Every subprocess is called as ``android --sdk <PATH> sdk ...`` so the SDK root
is always explicit and never inherited from a stale ANDROID_HOME.

Licenses: the CLI accepts the SDK license during install and writes
``<SDK>/licenses/android-sdk-license``. The GUI asks for explicit confirmation
when that file is missing and never calls ``sdkmanager --licenses``.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

try:  # GTK is optional so --self-test works on a headless box.
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

    HAVE_GTK = True
    GTK_IMPORT_ERROR = ""
except (ImportError, ValueError) as _exc:  # pragma: no cover - depends on host
    HAVE_GTK = False
    GTK_IMPORT_ERROR = str(_exc)

APP_ID = "io.github.minervarr.AndroidSdkInstaller"
APP_NAME = "Android SDK Installer"
APP_VERSION = "1.0"

CONFIG_DIR = (
    Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    / "android-sdk-gui"
)
CONFIG_FILE = CONFIG_DIR / "config.json"

LICENSE_FILE = "licenses/android-sdk-license"
LIST_TIMEOUT = 300
INFO_TIMEOUT = 180

UNSTABLE_RE = re.compile(
    r"(?:^|[-/])(alpha|beta|rc|canary|preview|dev)\d*", re.IGNORECASE
)
EXTRA_UNSTABLE = ("canary", "upsidedowncake")

# The CLI exits 0 even for "Package X not found", so failures have to be read
# from the output as well as from the exit status.
FATAL_RE = re.compile(
    r"(?i)(package .* not found|invalid version|permission denied|failed to|"
    r"could not|error:)"
)
WARN_RE = re.compile(r"(?i)(no url for|ignoring)")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def version_key(text: str) -> tuple[int, ...]:
    """Numeric sort key: 37.2 > 36.1 > 36.0.0."""
    return tuple(int(part) for part in re.findall(r"\d+", text))


def release_key(package_id: str) -> tuple[int, int, int]:
    """Sort key for platform/source releases.

    ``android-36-ext19`` is an extension of 36, not a release newer than
    36.1, so the base release always sorts first. Extensions and other
    suffixes land one notch below the matching base release.
    """
    tail = package_id.split("/", 1)[-1]
    if tail.startswith("android-"):
        tail = tail[len("android-") :]
    match = re.match(r"(\d+)(?:\.(\d+))?", tail)
    if not match:
        return (0, 0, 0)
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    exact = tail == match.group(0)
    return (major, minor, 0 if exact else -1)


def is_stable(package_id: str) -> bool:
    lowered = package_id.lower()
    if any(marker in lowered for marker in EXTRA_UNSTABLE):
        return False
    return not UNSTABLE_RE.search(package_id)


def package_sort_key(package: "Package") -> tuple[int, ...]:
    if package.family in ("platforms", "sources"):
        return release_key(package.id)
    return version_key(package.id)


def family_display(family: str) -> str:
    return family.replace("-", " ").capitalize()


def cli_env() -> dict[str, str]:
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env["CLICOLOR"] = "0"
    env["TERM"] = "dumb"
    for key in (
        "ANDROID_CLI_LAUNCHER_PID",
        "ANDROID_CLI_LAUNCHER_PATH",
        "ANDROID_CLI_LAUNCHER_VERSION",
        "ANDROID_CLI_FRESH_INSTALL",
    ):
        env.pop(key, None)
    return env


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for path in paths:
        try:
            key = str(path.expanduser().resolve())
        except OSError:
            key = str(path.expanduser())
        if key in seen:
            continue
        seen.add(key)
        out.append(path.expanduser())
    return out


def sdk_from_cli(cli: Path) -> Path | None:
    """Derive <sdk> from <sdk>/cmdline-tools/latest/bin/android."""
    try:
        resolved = cli.resolve()
    except OSError:
        return None
    try:
        if resolved.parent.name != "bin":
            return None
        if resolved.parent.parent.parent.name != "cmdline-tools":
            return None
        return resolved.parents[3]
    except IndexError:
        return None


def find_cli_candidates(explicit: str | Path | None = None) -> list[Path]:
    """Every plausible ``android`` executable, best first."""
    candidates: list[Path] = []

    if explicit:
        candidates.append(Path(explicit))
    env_cli = os.environ.get("ANDROID_CLI")
    if env_cli:
        candidates.append(Path(env_cli))
    which = shutil.which("android")
    if which:
        candidates.append(Path(which))

    roots: list[Path] = []
    for variable in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        value = os.environ.get(variable)
        if value:
            roots.append(Path(value))
    roots.extend(
        [
            Path.home() / "Android/Sdk",
            Path.home() / "Library/Android/sdk",
            Path.home() / "android-sdk",
            Path("/opt/android-sdk"),
            Path("/usr/lib/android-sdk"),
        ]
    )
    for root in roots:
        candidates.append(root / "cmdline-tools/latest/bin/android")
        try:
            for entry in sorted(root.glob("cmdline-tools/*/bin/android"), reverse=True):
                candidates.append(entry)
        except OSError:
            pass

    candidates.append(Path.home() / ".android/bin/android-cli")

    out: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        candidate = candidate.expanduser()
        try:
            key = str(candidate.resolve())
        except OSError:
            key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            out.append(candidate)
    return out


def find_sdk_candidates() -> list[Path]:
    paths: list[Path] = []
    for variable in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        value = os.environ.get(variable)
        if value:
            paths.append(Path(value))
    paths.extend(
        [
            Path.home() / "Android/Sdk",
            Path.home() / "Library/Android/sdk",
            Path.home() / "android-sdk",
            Path("/opt/android-sdk"),
        ]
    )
    return [path for path in _dedupe_paths(paths) if path.is_dir()]


def default_ndk_version(packages: dict[str, "Package"]) -> str | None:
    versions = [
        package.id.split("/", 1)[1]
        for package in packages.values()
        if package.family == "ndk" and package.installed and "/" in package.id
    ]
    if not versions:
        return None
    return max(versions, key=version_key)


def env_script(sdk: Path, ndk_version: str | None) -> str:
    lines = [
        "# Generated by android_sdk_gui.py",
        f"export ANDROID_HOME={shlex.quote(str(sdk))}",
        'export ANDROID_SDK_ROOT="$ANDROID_HOME"',
        'export PATH="$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH"',
    ]
    if ndk_version:
        lines.extend(
            [
                f'export ANDROID_NDK_HOME="$ANDROID_HOME/ndk/{ndk_version}"',
                'export ANDROID_NDK_ROOT="$ANDROID_NDK_HOME"',
            ]
        )
    return "\n".join(lines) + "\n"


def load_config() -> dict:
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(config: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        temporary = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
        temporary.write_text(
            json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        temporary.replace(CONFIG_FILE)
    except OSError:
        pass


def parse_info(text: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip():
            info[key.strip()] = value.strip()
    return info


# --------------------------------------------------------------------------- #
# Package catalog
# --------------------------------------------------------------------------- #

@dataclass
class Package:
    id: str
    family: str
    version: str
    description: str
    installed: bool
    installed_version: str


_COLUMN_SPLIT = re.compile(r"\s{2,}")


def parse_list_output(text: str) -> dict[str, Package]:
    """Parse ``android sdk list --all``.

    The tool prints two fixed-width sections:

        Installed packages:
          build-tools/36.0.0   unknown   ->  36.0.0  Android SDK Build-Tools 36
          platforms/android-36  2.0.0           Android SDK Platform 36
        Available packages:
          build-tools/37.0.0   37.0.0            Android SDK Build-Tools 37

    Rows installed by the old script have no package.xml metadata, so their
    local version is reported as ``unknown`` and the latest version follows
    the arrow.
    """
    packages: dict[str, Package] = {}
    section: str | None = None

    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Installed packages:"):
            section = "installed"
            continue
        if stripped.startswith("Available packages:"):
            section = "available"
            continue
        if stripped.startswith("("):
            # "(no installed packages)" and "(no installed packages match pattern …)"
            continue
        if section is None or not line.startswith(" "):
            continue

        parts = [part for part in _COLUMN_SPLIT.split(stripped) if part]
        if not parts:
            continue
        package_id = parts[0]
        rest = parts[1:]
        installed = section == "installed"

        if installed:
            if "->" in rest:
                arrow = rest.index("->")
                local = " ".join(rest[:arrow]).strip()
                after = rest[arrow + 1 :]
                version = after[0] if after else local
                description = " ".join(after[1:]).strip()
            else:
                local = rest[0] if rest else ""
                version = local
                description = " ".join(rest[1:]).strip()
            installed_version = "" if local == "unknown" else local
        else:
            version = rest[0] if rest else ""
            description = " ".join(rest[1:]).strip()
            installed_version = ""

        existing = packages.get(package_id)
        if existing is not None:
            if not installed:
                existing.version = version or existing.version
                existing.description = description or existing.description
            continue

        packages[package_id] = Package(
            id=package_id,
            family=package_id.split("/", 1)[0],
            version=version,
            description=description,
            installed=installed,
            installed_version=installed_version,
        )

    return packages


def stable_ids(
    packages: dict[str, Package], family: str, limit: int | None = None
) -> list[str]:
    items = [
        package
        for package in packages.values()
        if package.family == family and is_stable(package.id)
    ]
    items.sort(key=package_sort_key, reverse=True)
    ids = [package.id for package in items]
    return ids[:limit] if limit else ids


def system_image_parts(package_id: str) -> tuple[str, str, str] | None:
    parts = package_id.split("/")
    if len(parts) != 4 or parts[0] != "system-images":
        return None
    return parts[1], parts[2], parts[3]


VARIANT_PREFERENCE = [
    "google_apis_playstore",
    "google_apis",
    "default",
    "google_atd",
    "aosp_atd",
    "google_apis_playstore_tablet",
    "google_apis_tablet",
]
ARCH_PREFERENCE = ["x86_64", "arm64-v8a", "x86", "armeabi-v7a"]


def variant_key(variant: str) -> tuple[int, str]:
    if variant in VARIANT_PREFERENCE:
        return (VARIANT_PREFERENCE.index(variant), variant)
    return (len(VARIANT_PREFERENCE), variant)


def arch_key(arch: str) -> tuple[int, str]:
    if arch in ARCH_PREFERENCE:
        return (ARCH_PREFERENCE.index(arch), arch)
    return (len(ARCH_PREFERENCE), arch)


def host_arch() -> str | None:
    machine = platform.machine().lower()
    return {
        "x86_64": "x86_64",
        "amd64": "x86_64",
        "aarch64": "arm64-v8a",
        "arm64": "arm64-v8a",
        "x86": "x86",
        "i686": "x86",
        "armv7l": "armeabi-v7a",
    }.get(machine)


# --------------------------------------------------------------------------- #
# CLI wrapper
# --------------------------------------------------------------------------- #

class CliError(RuntimeError):
    pass


def cli_command(cli: Path, sdk: Path | None, args: list[str]) -> list[str]:
    command = [str(cli)]
    if sdk is not None:
        command += ["--sdk", str(sdk)]
    return command + args


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        pass


def _terminate_group(proc: subprocess.Popen) -> None:
    _signal_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGKILL)


def run_cli(
    cli: Path, sdk: Path | None, args: list[str], timeout: int = LIST_TIMEOUT
) -> str:
    command = cli_command(cli, sdk, args)
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=cli_env(),
            start_new_session=True,
        )
    except OSError as exc:
        raise CliError(f"cannot run {command[0]}: {exc}") from exc
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_group(proc)
        proc.communicate()
        raise CliError(f"timed out after {timeout}s: {shlex.join(command)}")
    if proc.returncode != 0:
        tail = "\n".join(output.strip().splitlines()[-8:])
        raise CliError(f"{shlex.join(command)}\nexit {proc.returncode}\n{tail}")
    return output


def get_info(cli: Path, sdk: Path | None) -> dict[str, str]:
    return parse_info(run_cli(cli, sdk, ["info"], INFO_TIMEOUT))


def list_packages(cli: Path, sdk: Path | None) -> dict[str, Package]:
    output = run_cli(cli, sdk, ["sdk", "list", "--all"], LIST_TIMEOUT)
    return parse_list_output(output)


# --------------------------------------------------------------------------- #
# GTK application
# --------------------------------------------------------------------------- #

if HAVE_GTK:

    class PackageRow:
        """One recommended package with an optional version dropdown."""

        def __init__(
            self,
            window: "SdkWindow",
            title: str,
            subtitle: str,
            ids: list[str],
        ) -> None:
            self.window = window
            self.title = title
            self.base_subtitle = subtitle
            self.ids = ids
            self.index = 0

            self.check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            self.check.connect("toggled", self._on_toggled)

            self.row = Adw.ActionRow(title=title, subtitle=subtitle)
            self.row.add_prefix(self.check)
            self.row.set_activatable_widget(self.check)

            self.combo: Gtk.DropDown | None = None
            if len(ids) > 1:
                labels = [self._label(index) for index in range(len(ids))]
                self.combo = Gtk.DropDown(
                    model=Gtk.StringList.new(labels), valign=Gtk.Align.CENTER
                )
                self.combo.set_tooltip_text("Version")
                self.combo.connect("notify::selected", self._on_combo_changed)
                self.row.add_suffix(self.combo)

            self.refresh()

        def _label(self, index: int) -> str:
            package_id = self.ids[index]
            return package_id.split("/", 1)[1] if "/" in package_id else package_id

        @property
        def current_id(self) -> str:
            return self.ids[self.index] if self.ids else ""

        def _on_toggled(self, button: Gtk.CheckButton) -> None:
            if self.window.updating:
                return
            package_id = self.current_id
            if not package_id:
                return
            if button.get_active():
                self.window.select(package_id)
            else:
                self.window.deselect(package_id)

        def _on_combo_changed(self, combo: Gtk.DropDown, _pspec) -> None:
            if self.window.updating:
                return
            previous = self.current_id
            selected = combo.get_selected()
            if selected < 0 or selected >= len(self.ids):
                return
            self.index = selected
            current = self.current_id
            if current == previous:
                return
            active = self.check.get_active()
            self.window.selection.discard(previous)
            if active and current:
                self.window.selection.add(current)
            self.refresh()
            self.window.selection_changed()

        def refresh(self) -> None:
            package_id = self.current_id
            available = package_id in self.window.available_ids
            installed = package_id in self.window.installed_ids
            with self.window.guard():
                self.check.set_sensitive(bool(package_id) and available and not installed)
                if installed or not available or not package_id:
                    self.check.set_active(False)
            if installed:
                state = "installed"
            elif available:
                state = ""
            else:
                state = "not in catalog"
            subtitle = " · ".join(
                part for part in (self.base_subtitle, state) if part
            )
            self.row.set_subtitle(subtitle)

    class SdkWindow(Adw.ApplicationWindow):
        def __init__(
            self,
            application: Adw.Application,
            sdk: Path | None = None,
            cli: Path | None = None,
        ) -> None:
            super().__init__(application=application)
            self.set_title(APP_NAME)
            self.set_default_size(1040, 820)
            self.set_size_request(560, 420)

            self.config = load_config()
            self.queue: queue.Queue = queue.Queue()
            self._guard_depth = 0
            self._proc: subprocess.Popen | None = None
            self._proc_lock = threading.Lock()
            self.cancel_event = threading.Event()

            self.cli = cli or self._resolve_cli()
            self.sdk = sdk or self._resolve_sdk()

            self.packages: dict[str, Package] = {}
            self.available_ids: set[str] = set()
            self.installed_ids: set[str] = set()
            self.selection: set[str] = set()
            self.info: dict[str, str] = {}

            self.busy = False
            self.loading = False
            self.first_load = True
            self.on_loaded = None
            self._pulse_source: int | None = None
            self._catalog_token = 0
            self._loading_key: tuple[str, str] | None = None

            self._rec_groups: list[Adw.PreferencesGroup] = []
            self.rec_rows: list[PackageRow] = []
            self.essential_rows: list[tuple[PackageRow, str]] = []
            self.all_checks: dict[str, Gtk.CheckButton] = {}
            self._si_api_options: list[str] = []
            self._si_variant_options: list[str] = []
            self._si_arch_options: list[str] = []
            self._si_api: str | None = None
            self._si_variant: str | None = None
            self._si_arch: str | None = None
            self._si_check: Gtk.CheckButton | None = None
            self._si_row: Adw.ActionRow | None = None
            self._si_api_row: Adw.ComboRow | None = None
            self._si_variant_row: Adw.ComboRow | None = None
            self._si_arch_row: Adw.ComboRow | None = None
            self._si_sync_source: int | None = None
            self._si_pending: bool | None = None

            self._build_ui()
            self._build_actions()
            GLib.timeout_add(80, self._pump)
            GLib.idle_add(self._startup)

        # -- resolution ----------------------------------------------------

        def _resolve_cli(self) -> Path | None:
            configured = self.config.get("cli") if isinstance(self.config, dict) else None
            candidates = find_cli_candidates(configured)
            return candidates[0] if candidates else None

        def _resolve_sdk(self) -> Path:
            configured = self.config.get("sdk") if isinstance(self.config, dict) else None
            if configured:
                return Path(configured).expanduser()
            for variable in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
                value = os.environ.get(variable)
                if value:
                    return Path(value).expanduser()
            if self.cli:
                derived = sdk_from_cli(self.cli)
                if derived:
                    return derived
            roots = find_sdk_candidates()
            if roots:
                return roots[0]
            return Path.home() / "Android/Sdk"

        # -- guard ---------------------------------------------------------

        @contextmanager
        def guard(self):
            self._guard_depth += 1
            try:
                yield
            finally:
                self._guard_depth -= 1

        @property
        def updating(self) -> bool:
            return self._guard_depth > 0

        # -- UI ------------------------------------------------------------

        def _build_ui(self) -> None:
            header = Adw.HeaderBar()

            self.stack = Adw.ViewStack()
            self.page_recommended = Adw.PreferencesPage()
            self.page_all = self._build_all_page()
            self.stack.add_titled_with_icon(
                self.page_recommended,
                "recommended",
                "Recommended",
                "starred-symbolic",
            )
            self.stack.add_titled_with_icon(
                self.page_all, "all", "All packages", "view-list-symbolic"
            )

            switcher = Adw.ViewSwitcher()
            switcher.set_stack(self.stack)
            switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
            header.set_title_widget(switcher)

            menu = Gio.Menu()
            menu.append("Refresh catalog", "win.refresh")
            menu.append("Update installed packages", "win.update-all")
            menu.append("Write env.sh", "win.write-env")
            menu.append("SDK details", "win.details")
            about_section = Gio.Menu()
            about_section.append("About", "app.about")
            menu.append_section(None, about_section)

            menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic")
            menu_button.set_menu_model(menu)
            menu_button.set_tooltip_text("Menu")
            header.pack_end(menu_button)

            self._build_sdk_bar()

            toolbar = Adw.ToolbarView()
            toolbar.add_top_bar(header)
            toolbar.add_top_bar(self.sdk_bar)
            toolbar.set_content(self.stack)
            toolbar.add_bottom_bar(self._build_bottom_bar())

            self.toast_overlay = Adw.ToastOverlay()
            self.toast_overlay.set_child(toolbar)
            self.set_content(self.toast_overlay)

            self._populate_loading()
            self._populate_all()
            self.connect("close-request", self._on_close_request)

        def _build_sdk_bar(self) -> None:
            self.sdk_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            self.sdk_bar.set_margin_top(6)
            self.sdk_bar.set_margin_bottom(6)
            self.sdk_bar.set_margin_start(12)
            self.sdk_bar.set_margin_end(12)

            row = Gtk.Box(spacing=8)
            label = Gtk.Label(label="SDK")
            label.add_css_class("dim-label")
            row.append(label)

            self.sdk_entry = Gtk.Entry(hexpand=True)
            self.sdk_entry.set_text(str(self.sdk))
            self.sdk_entry.set_placeholder_text("/path/to/Android/Sdk")
            self.sdk_entry.connect("activate", self._on_sdk_entry)
            row.append(self.sdk_entry)

            folder_button = Gtk.Button(icon_name="folder-open-symbolic")
            folder_button.set_tooltip_text("Choose the SDK root directory")
            folder_button.connect("clicked", lambda *_: self._choose_sdk_folder())
            row.append(folder_button)

            self.refresh_button = Gtk.Button(icon_name="view-refresh-symbolic")
            self.refresh_button.set_tooltip_text("Reload the package catalog")
            self.refresh_button.connect("clicked", lambda *_: self.refresh())
            row.append(self.refresh_button)

            self.sdk_bar.append(row)

            self.sdk_status = Gtk.Label(xalign=0.0)
            self.sdk_status.add_css_class("dim-label")
            self.sdk_status.set_ellipsize(Pango.EllipsizeMode.END)
            self.sdk_status.set_margin_start(40)
            self.sdk_bar.append(self.sdk_status)
            self._update_sdk_status()

        def _build_bottom_bar(self) -> Gtk.Widget:
            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            outer.append(Gtk.Separator())

            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            inner.set_margin_top(8)
            inner.set_margin_bottom(8)
            inner.set_margin_start(12)
            inner.set_margin_end(12)

            self.log_buffer = Gtk.TextBuffer()
            self.log_view = Gtk.TextView(buffer=self.log_buffer)
            self.log_view.set_editable(False)
            self.log_view.set_cursor_visible(False)
            self.log_view.set_monospace(True)
            self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            self.log_view.set_top_margin(6)
            self.log_view.set_bottom_margin(6)
            self.log_view.set_left_margin(6)
            self.log_view.set_right_margin(6)
            log_scroll = Gtk.ScrolledWindow()
            log_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            log_scroll.set_min_content_height(150)
            log_scroll.set_max_content_height(260)
            log_scroll.set_child(self.log_view)
            self.log_revealer = Gtk.Revealer()
            self.log_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
            self.log_revealer.set_child(log_scroll)
            inner.append(self.log_revealer)

            controls = Gtk.Box(spacing=8)
            self.status_label = Gtk.Label(label="Starting…", xalign=0.0, hexpand=True)
            self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
            controls.append(self.status_label)

            self.log_toggle = Gtk.ToggleButton(label="Log")
            self.log_toggle.connect("toggled", self._on_log_toggled)
            controls.append(self.log_toggle)

            self.cancel_button = Gtk.Button(label="Cancel")
            self.cancel_button.add_css_class("destructive-action")
            self.cancel_button.set_visible(False)
            self.cancel_button.connect("clicked", lambda *_: self.cancel())
            controls.append(self.cancel_button)

            self.install_button = Gtk.Button(label="Install selected")
            self.install_button.add_css_class("suggested-action")
            self.install_button.set_sensitive(False)
            self.install_button.connect("clicked", lambda *_: self._confirm_install())
            controls.append(self.install_button)
            inner.append(controls)

            progress_row = Gtk.Box(spacing=8)
            self.spinner = Gtk.Spinner()
            self.spinner.set_visible(False)
            progress_row.append(self.spinner)

            self.progress_label = Gtk.Label(label="", xalign=0.0, hexpand=True)
            self.progress_label.add_css_class("dim-label")
            self.progress_label.set_ellipsize(Pango.EllipsizeMode.END)
            progress_row.append(self.progress_label)

            self.progress = Gtk.ProgressBar()
            self.progress.set_size_request(240, -1)
            self.progress.set_show_text(False)
            progress_row.append(self.progress)
            inner.append(progress_row)

            outer.append(inner)
            return outer

        def _build_all_page(self) -> Gtk.Widget:
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

            bar = Gtk.Box(spacing=8)
            bar.set_margin_top(10)
            bar.set_margin_bottom(6)
            bar.set_margin_start(12)
            bar.set_margin_end(12)

            self.search_entry = Gtk.SearchEntry(hexpand=True)
            self.search_entry.set_placeholder_text("Filter by name or description…")
            self.search_entry.connect("search-changed", self._on_filter_changed)
            bar.append(self.search_entry)

            self.family_dropdown = Gtk.DropDown(model=Gtk.StringList.new(["All families"]))
            self.family_dropdown.set_tooltip_text("Package family")
            self.family_dropdown.connect("notify::selected", self._on_family_changed)
            bar.append(self.family_dropdown)

            select_all = Gtk.Button(label="Select all shown")
            select_all.connect("clicked", lambda *_: self._select_all_shown())
            bar.append(select_all)

            page.append(bar)

            self.shown_label = Gtk.Label(xalign=0.0)
            self.shown_label.add_css_class("dim-label")
            self.shown_label.set_margin_start(14)
            self.shown_label.set_margin_bottom(4)
            page.append(self.shown_label)

            self.all_list = Gtk.ListBox()
            self.all_list.set_selection_mode(Gtk.SelectionMode.NONE)
            self.all_list.set_filter_func(self._filter_all_row)

            scroll = Gtk.ScrolledWindow(vexpand=True)
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_child(self.all_list)
            page.append(scroll)

            self.family_choice = "All families"
            self.search_text = ""
            return page

        # -- actions -------------------------------------------------------

        def _build_actions(self) -> None:
            for name, callback in (
                ("refresh", self.refresh),
                ("update-all", self._confirm_update_all),
                ("write-env", self._confirm_write_env),
                ("details", self._show_details),
            ):
                action = Gio.SimpleAction.new(name, None)
                action.connect("activate", lambda *_args, cb=callback: cb())
                self.add_action(action)

            about = Gio.SimpleAction.new("about", None)
            about.connect("activate", lambda *_: self._show_about())
            self.get_application().add_action(about)

        def _on_close_request(self, *_args) -> bool:
            if self.busy:
                self.cancel()
            return False

        # -- startup -------------------------------------------------------

        def _startup(self) -> bool:
            if self.cli is None:
                self.status_label.set_text("android CLI not found")
                self._update_sdk_status()
                self._onboard()
                return False
            self.refresh()
            return False

        def _reset_system_image(self) -> None:
            self._si_check = None
            self._si_row = None
            self._si_api_row = None
            self._si_variant_row = None
            self._si_arch_row = None
            self._si_api = None
            self._si_variant = None
            self._si_arch = None
            self._si_api_options = []
            self._si_variant_options = []
            self._si_arch_options = []
            self._si_pending = None
            if self._si_sync_source is not None:
                GLib.source_remove(self._si_sync_source)
                self._si_sync_source = None

        def _populate_loading(self) -> None:
            for group in self._rec_groups:
                self.page_recommended.remove(group)
            self._rec_groups = []
            self._reset_system_image()
            group = Adw.PreferencesGroup(title="Package catalog")
            row = Adw.ActionRow(
                title="Reading android sdk list --all…",
                subtitle="The catalog is cached by the command-line tool, so this is usually quick.",
            )
            spinner = Gtk.Spinner()
            spinner.start()
            row.add_prefix(spinner)
            group.add(row)
            self.page_recommended.add(group)
            self._rec_groups.append(group)

        # -- catalog -------------------------------------------------------

        def refresh(self, force: bool = False) -> None:
            if self.busy:
                return
            if self.cli is None:
                self._onboard()
                return
            key = (str(self.cli), str(self.sdk))
            if self.loading and self._loading_key == key and not force:
                return
            self._loading_key = key
            self._catalog_token += 1
            token = self._catalog_token
            cli, sdk = self.cli, self.sdk
            self.loading = True
            self.progress_label.set_text("Reading package catalog…")
            self._update_spinner()
            self.status_label.set_text("Reading package catalog…")
            threading.Thread(
                target=self._refresh_worker, args=(token, cli, sdk), daemon=True
            ).start()

        def _refresh_worker(self, token: int, cli: Path, sdk: Path) -> None:
            try:
                info = get_info(cli, sdk)
                self.queue.put(("info", token, info))
            except Exception as exc:  # noqa: BLE001 - report, keep going
                self.queue.put(("log", f"info: {exc}"))

            try:
                packages = list_packages(cli, sdk)
            except Exception as exc:  # noqa: BLE001 - shown in the UI
                self.queue.put(("refresh_error", token, str(exc)))
                return
            self.queue.put(("packages", token, packages))

        def _apply_packages(self, packages: dict[str, Package]) -> None:
            self.packages = packages
            self.available_ids = set(packages)
            self.installed_ids = {
                package.id for package in packages.values() if package.installed
            }
            with self.guard():
                self.selection &= self.available_ids - self.installed_ids

            self._populate_recommended()
            self._populate_all()
            self.selection_changed()

            self.loading = False
            self._update_spinner()
            self.status_label.set_text(
                f"{len(self.available_ids)} packages available · "
                f"{len(self.installed_ids)} installed"
            )
            self.progress_label.set_text(f"{len(self.available_ids)} packages in catalog")
            self.progress.set_fraction(0.0)
            if self.on_loaded is not None:
                self.on_loaded(len(self.packages), len(self.installed_ids))

        def _populate_recommended(self) -> None:
            for group in self._rec_groups:
                self.page_recommended.remove(group)
            self._rec_groups = []
            self.rec_rows = []
            self.essential_rows = []
            self._reset_system_image()

            essentials = Adw.PreferencesGroup(
                title="Essentials",
                description="Everything a normal Android build needs. Already installed packages are disabled.",
            )
            self._add_cmdline_row(essentials)

            essentials.add(
                self._add_choice(
                    "Platform tools",
                    "adb, fastboot and the device bridge",
                    stable_ids(self.packages, "platform-tools"),
                ).row
            )
            self.essential_rows.append((self.rec_rows[-1], "platform-tools"))

            build_tools = self._add_choice(
                "Build tools",
                "aapt2, d8, apksigner and the packaging tools",
                stable_ids(self.packages, "build-tools", limit=14),
            )
            essentials.add(build_tools.row)
            self.essential_rows.append((build_tools, "build-tools"))

            platforms = self._add_choice(
                "Android platform",
                "android.jar for the selected API level",
                stable_ids(self.packages, "platforms", limit=16),
            )
            essentials.add(platforms.row)
            self.essential_rows.append((platforms, "platforms"))

            recommended = Adw.PreferencesGroup(
                title="Recommended",
                description="Emulator, native toolchain and the supporting packages most projects use.",
            )
            recommended.add(
                self._add_choice(
                    "Emulator",
                    "QEMU-based Android emulator",
                    stable_ids(self.packages, "emulator"),
                ).row
            )
            recommended.add(
                self._add_choice(
                    "NDK",
                    "Clang toolchain for native code",
                    stable_ids(self.packages, "ndk", limit=14),
                ).row
            )
            recommended.add(
                self._add_choice(
                    "SDK sources",
                    "Java sources for the platform, useful for debugging",
                    stable_ids(self.packages, "sources", limit=10),
                ).row
            )
            recommended.add(
                self._add_choice(
                    "CMake",
                    "Native build system used by AGP externalNativeBuild",
                    stable_ids(self.packages, "cmake", limit=10),
                ).row
            )

            self._rec_groups = [essentials, recommended]
            self.page_recommended.add(essentials)
            self.page_recommended.add(recommended)

            image_group = self._build_system_image_group()
            if image_group is not None:
                self._rec_groups.append(image_group)
                self.page_recommended.add(image_group)

            if self.first_load:
                families_with_install = {
                    package.family for package in self.packages.values() if package.installed
                }
                for row, family in self.essential_rows:
                    if family in families_with_install or row.current_id not in self.available_ids:
                        continue
                    with self.guard():
                        row.check.set_active(True)
                    self.selection.add(row.current_id)
                self.first_load = False

        def _add_cmdline_row(self, group: Adw.PreferencesGroup) -> None:
            versions = [
                package.installed_version or package.version
                for package in self.packages.values()
                if package.family == "cmdline-tools" and package.installed
            ]
            installed = bool(versions)
            row = Adw.ActionRow(
                title="Command-line tools",
                subtitle="Provides the android CLI"
                + (f" · installed {versions[0]}" if installed else " · required to install anything"),
            )
            badge = Gtk.Label(label="installed" if installed else "missing")
            badge.add_css_class("dim-label")
            row.add_suffix(badge)
            group.add(row)

        def _add_choice(
            self,
            title: str,
            subtitle: str,
            ids: list[str],
        ) -> PackageRow:
            row = PackageRow(self, title, subtitle, ids)
            self.rec_rows.append(row)
            return row

        # -- system image picker -------------------------------------------

        def _system_images(self) -> list[tuple[str, str, str]]:
            images: list[tuple[str, str, str]] = []
            for package in self.packages.values():
                if package.family != "system-images" or not is_stable(package.id):
                    continue
                parts = system_image_parts(package.id)
                if parts:
                    images.append(parts)
            return images

        def _build_system_image_group(self) -> Adw.PreferencesGroup | None:
            images = self._system_images()
            if not images:
                return None

            group = Adw.PreferencesGroup(
                title="Emulator image",
                description="A system image is required to create an AVD; the emulator package alone is not enough.",
            )

            self._si_row = Adw.ActionRow(title="System image")
            self._si_check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            self._si_check.connect("toggled", self._on_si_toggled)
            self._si_row.add_prefix(self._si_check)
            self._si_row.set_activatable_widget(self._si_check)
            group.add(self._si_row)

            self._si_api = None
            self._si_variant = None
            self._si_arch = None

            self._si_api_row = Adw.ComboRow(title="API level")
            self._si_variant_row = Adw.ComboRow(title="Variant")
            self._si_variant_row.set_subtitle("ps16k images use 16 KB memory pages")
            self._si_arch_row = Adw.ComboRow(title="Architecture")
            for row in (self._si_api_row, self._si_variant_row, self._si_arch_row):
                group.add(row)
                row.connect("notify::selected", self._on_si_combo_changed)

            self._si_rebuild()
            self._si_sync()
            return group

        def _si_rebuild(self) -> None:
            images = self._system_images()
            if not images or self._si_api_row is None:
                return
            with self.guard():
                apis = sorted(
                    {api for api, _variant, _arch in images},
                    key=version_key,
                    reverse=True,
                )
                api = self._si_api if self._si_api in apis else apis[0]
                self._si_api = api

                variants = sorted(
                    {variant for candidate, variant, _arch in images if candidate == api},
                    key=variant_key,
                )
                if not variants:
                    self._si_variant = None
                    self._si_arch = None
                    self._si_variant_options = []
                    self._si_arch_options = []
                    return
                variant = (
                    self._si_variant
                    if self._si_variant in variants
                    else variants[0]
                )
                self._si_variant = variant

                arches = sorted(
                    {
                        arch
                        for candidate, candidate_variant, arch in images
                        if candidate == api and candidate_variant == variant
                    },
                    key=arch_key,
                )
                if not arches:
                    self._si_arch = None
                    self._si_arch_options = []
                    return
                host = host_arch()
                arch = (
                    self._si_arch
                    if self._si_arch in arches
                    else (host if host in arches else arches[0])
                )
                self._si_arch = arch

                self._si_api_options = apis
                self._si_variant_options = variants
                self._si_arch_options = arches

                self._set_combo(
                    self._si_api_row,
                    [candidate.removeprefix("android-") for candidate in apis],
                    apis.index(api),
                )
                self._set_combo(self._si_variant_row, variants, variants.index(variant))
                self._set_combo(self._si_arch_row, arches, arches.index(arch))

        @staticmethod
        def _set_combo(row: Adw.ComboRow, labels: list[str], index: int) -> None:
            # Replacing the model of a row from inside its own notify::selected
            # handler deadlocks GTK, so callers must never do that synchronously.
            # Only touch the widget when the labels actually changed.
            model = row.get_model()
            if model is None:
                current: list[str] = []
            else:
                current = [
                    model.get_string(position)
                    for position in range(model.get_n_items())
                ]
            if current != labels:
                row.set_model(Gtk.StringList.new(labels))
            if row.get_selected() != index:
                row.set_selected(index)

        @staticmethod
        def _combo_choice(row: Adw.ComboRow, options: list[str]) -> str | None:
            index = row.get_selected()
            if 0 <= index < len(options):
                return options[index]
            return None

        def _si_current(self) -> str | None:
            if not (self._si_api and self._si_variant and self._si_arch):
                return None
            return f"system-images/{self._si_api}/{self._si_variant}/{self._si_arch}"

        def _on_si_combo_changed(self, row: Adw.ComboRow, _pspec) -> None:
            if self.updating or self._si_row is None:
                return
            previous = self._si_current()
            if row is self._si_api_row:
                self._si_api = self._combo_choice(row, self._si_api_options)
                self._si_variant = None
                self._si_arch = None
            elif row is self._si_variant_row:
                self._si_variant = self._combo_choice(row, self._si_variant_options)
                self._si_arch = None
            elif row is self._si_arch_row:
                self._si_arch = self._combo_choice(row, self._si_arch_options)
            else:
                return

            if self._si_check is not None and self._si_check.get_active() and previous:
                self.selection.discard(previous)
            # Rebuilding the combo rows (new models) from inside this signal
            # emission hangs GTK; do it once the emission has finished.
            self._si_pending = True
            if self._si_sync_source is None:
                self._si_sync_source = GLib.idle_add(self._si_apply_pending)

        def _si_apply_pending(self) -> bool:
            self._si_sync_source = None
            pending, self._si_pending = self._si_pending, None
            if not pending or self._si_row is None:
                return False
            self._si_rebuild()
            current = self._si_current()
            active = bool(self._si_check and self._si_check.get_active())
            if active and current:
                self.selection.add(current)
            self._si_sync()
            self.selection_changed()
            return False

        def _on_si_toggled(self, button: Gtk.CheckButton) -> None:
            if self.updating or self._si_check is None:
                return
            package_id = self._si_current()
            if not package_id:
                return
            if button.get_active():
                self.selection.add(package_id)
            else:
                self.selection.discard(package_id)
            self.selection_changed()

        def _si_sync(self) -> None:
            if self._si_check is None or self._si_row is None:
                return
            package_id = self._si_current()
            available = bool(package_id) and package_id in self.available_ids
            installed = bool(package_id) and package_id in self.installed_ids
            with self.guard():
                self._si_check.set_sensitive(available and not installed)
                if not package_id or installed:
                    self._si_check.set_active(False)
                else:
                    self._si_check.set_active(package_id in self.selection)
            if package_id:
                state = (
                    "installed"
                    if installed
                    else ("available" if available else "not in catalog")
                )
                self._si_row.set_subtitle(f"{package_id} · {state}")
            else:
                self._si_row.set_subtitle("No system image for this selection")

        # -- all packages --------------------------------------------------

        def _populate_all(self) -> None:
            with self.guard():
                child = self.all_list.get_first_child()
                while child is not None:
                    self.all_list.remove(child)
                    child = self.all_list.get_first_child()
            self.all_checks = {}

            families = sorted({package.family for package in self.packages.values()})
            current = self.family_choice
            with self.guard():
                self.family_dropdown.set_model(
                    Gtk.StringList.new(["All families"] + families)
                )
                self.family_dropdown.set_selected(
                    families.index(current) + 1 if current in families else 0
                )
            self.family_choice = (
                current if current in families else "All families"
            )

            def all_sort_key(item: Package) -> tuple:
                descending = tuple(-value for value in package_sort_key(item))
                return (item.family, descending, item.id)

            for package in sorted(self.packages.values(), key=all_sort_key):
                self.all_list.append(self._make_all_row(package))

            self.all_list.invalidate_filter()
            self._update_shown_count()

        def _make_all_row(self, package: Package) -> Gtk.ListBoxRow:
            row = Gtk.ListBoxRow()
            row.set_activatable(False)
            row.set_selectable(False)
            row.pkg = package  # type: ignore[attr-defined]

            box = Gtk.Box(spacing=10)
            box.set_margin_top(3)
            box.set_margin_bottom(3)
            box.set_margin_start(6)
            box.set_margin_end(6)

            check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            check.set_sensitive(not package.installed)
            if package.installed:
                check.set_tooltip_text("Already installed")
            check.connect("toggled", self._on_all_toggled, package.id)
            box.append(check)

            name = Gtk.Label(label=package.id, xalign=0.0, hexpand=True)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            box.append(name)

            description = Gtk.Label(label=package.description, xalign=0.0)
            description.add_css_class("dim-label")
            description.set_ellipsize(Pango.EllipsizeMode.END)
            description.set_size_request(220, -1)
            box.append(description)

            if package.installed:
                version_text = package.installed_version or "version unknown"
                suffix = f"installed · {version_text}"
            else:
                suffix = package.version
            version = Gtk.Label(label=suffix, xalign=1.0)
            version.add_css_class("dim-label")
            version.set_size_request(96, -1)
            box.append(version)

            row.set_child(box)
            self.all_checks[package.id] = check
            return row

        def _on_all_toggled(self, button: Gtk.CheckButton, package_id: str) -> None:
            if self.updating:
                return
            if button.get_active():
                self.selection.add(package_id)
            else:
                self.selection.discard(package_id)
            self.selection_changed()

        def _on_family_changed(self, dropdown: Gtk.DropDown, _pspec) -> None:
            if self.updating:
                return
            index = dropdown.get_selected()
            model = dropdown.get_model()
            if model is not None and 0 <= index < model.get_n_items():
                self.family_choice = model.get_string(index) or "All families"
            self.all_list.invalidate_filter()
            self._update_shown_count()

        def _on_filter_changed(self, entry: Gtk.SearchEntry) -> None:
            self.search_text = entry.get_text().strip().lower()
            self.all_list.invalidate_filter()
            self._update_shown_count()

        def _matches(self, package: Package) -> bool:
            if (
                self.family_choice
                and self.family_choice != "All families"
                and package.family != self.family_choice
            ):
                return False
            if not self.search_text:
                return True
            return (
                self.search_text in package.id.lower()
                or self.search_text in package.description.lower()
            )

        def _filter_all_row(self, row: Gtk.ListBoxRow) -> bool:
            package = getattr(row, "pkg", None)
            if package is None:
                return False
            return self._matches(package)

        def _update_shown_count(self) -> None:
            shown = sum(1 for package in self.packages.values() if self._matches(package))
            self.shown_label.set_text(
                f"{shown} of {len(self.packages)} packages shown"
            )

        def _select_all_shown(self) -> None:
            chosen = 0
            for package_id, package in self.packages.items():
                if package.installed or not self._matches(package):
                    continue
                self.selection.add(package_id)
                chosen += 1
            self.selection_changed()
            self._toast(
                f"Selected {chosen} package{'s' if chosen != 1 else ''}"
                if chosen
                else "Nothing to select"
            )

        # -- selection -----------------------------------------------------

        def select(self, package_id: str) -> None:
            self.selection.add(package_id)
            self.selection_changed()

        def deselect(self, package_id: str) -> None:
            self.selection.discard(package_id)
            self.selection_changed()

        def selection_changed(self) -> None:
            if self.updating:
                return
            with self.guard():
                valid = self.available_ids - self.installed_ids
                self.selection &= valid
                for row in self.rec_rows:
                    row.check.set_active(row.current_id in self.selection)
                if self._si_check is not None:
                    current = self._si_current()
                    self._si_check.set_active(
                        bool(current) and current in self.selection
                    )
                for package_id, check in self.all_checks.items():
                    check.set_active(package_id in self.selection)
            self._update_install_button()

        def _update_install_button(self) -> None:
            count = len(self.selection)
            self.install_button.set_label(
                f"Install selected ({count})" if count else "Install selected"
            )
            self.install_button.set_sensitive(count > 0 and not self.busy)

        def _ordered_selection(self) -> list[str]:
            ordered: list[str] = []
            seen: set[str] = set()
            for row in self.rec_rows:
                package_id = row.current_id
                if package_id in self.selection and package_id not in seen:
                    ordered.append(package_id)
                    seen.add(package_id)
            current_image = self._si_current()
            if current_image and current_image in self.selection and current_image not in seen:
                ordered.append(current_image)
                seen.add(current_image)
            for package_id in sorted(self.selection):
                if package_id not in seen:
                    ordered.append(package_id)
                    seen.add(package_id)
            return ordered

        # -- install -------------------------------------------------------

        def _confirm_install(self) -> None:
            if self.busy:
                return
            ids = [
                package_id
                for package_id in self._ordered_selection()
                if package_id not in self.installed_ids
            ]
            if not ids:
                self._toast("Nothing to install")
                return
            if self.cli is None:
                self._onboard()
                return
            if self.sdk.exists() and not os.access(self.sdk, os.W_OK):
                self._toast(f"{self.sdk} is not writable")
                return

            commands = [
                shlex.join(
                    cli_command(self.cli, self.sdk, ["sdk", "install", package_id])
                )
                for package_id in ids
            ]
            shown_commands = commands[:12]
            preview_text = "\n".join(shown_commands)
            if len(commands) > len(shown_commands):
                preview_text += f"\n… and {len(commands) - len(shown_commands)} more"
            frame = self._preview_frame(preview_text)

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            box.append(frame)

            license_path = self.sdk / LICENSE_FILE
            needs_license = not license_path.is_file()
            accept: Gtk.CheckButton | None = None
            if needs_license:
                accept = Gtk.CheckButton(label="I accept the Android SDK license terms")
                box.append(accept)
                link = Gtk.LinkButton(
                    uri="https://developer.android.com/studio/terms",
                    label="SDK license terms",
                )
                box.append(link)

            dialog = Adw.AlertDialog(
                heading=f"Install {len(ids)} package{'s' if len(ids) != 1 else ''}?",
                body=(
                    "The android CLI records license acceptance in "
                    f"{license_path}. It is written during the first install."
                    if needs_license
                    else f"Target SDK: {self.sdk}"
                ),
            )
            dialog.set_extra_child(box)
            dialog.set_content_width(640)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("install", "Install")
            dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("install")
            dialog.set_close_response("cancel")
            if needs_license:
                dialog.set_response_enabled("install", False)
                assert accept is not None
                accept.connect(
                    "toggled",
                    lambda button: dialog.set_response_enabled(
                        "install", button.get_active()
                    ),
                )
            dialog.connect("response", self._on_install_response, ids)
            dialog.present(self)

        def _on_install_response(
            self, _dialog: Adw.AlertDialog, response: str, ids: list[str]
        ) -> None:
            if response != "install":
                return
            self._start_install(ids)

        def _start_install(self, ids: list[str]) -> None:
            self.cancel_event.clear()
            self.log_buffer.set_text("")
            self.log_revealer.set_reveal_child(True)
            self.log_toggle.set_active(True)
            self._set_busy(True)
            self.progress.set_fraction(0.0)
            self.progress_label.set_text(f"0 / {len(ids)}")
            threading.Thread(
                target=self._install_worker, args=(ids,), daemon=True
            ).start()

        def _install_worker(self, ids: list[str]) -> None:
            token = self._catalog_token
            cli, sdk = self.cli, self.sdk
            failures: list[tuple[str, str]] = []
            cancelled = False
            try:
                for index, package_id in enumerate(ids, start=1):
                    if self.cancel_event.is_set():
                        cancelled = True
                        break
                    self.queue.put(("progress", index - 1, len(ids), package_id))
                    ok, detail = self._install_one(package_id, cli, sdk)
                    if self.cancel_event.is_set():
                        cancelled = True
                        self.queue.put(
                            ("pkg_done", index, len(ids), package_id, False, "cancelled")
                        )
                        break
                    if not ok:
                        failures.append((package_id, detail))
                    self.queue.put(("pkg_done", index, len(ids), package_id, ok, detail))
            except Exception as exc:  # noqa: BLE001 - never leave the UI stuck
                self.queue.put(("log", f"error: {exc}"))
                failures.append(("(internal)", str(exc)))
            finally:
                self.queue.put(("log", "refreshing package list…"))
                try:
                    if cli is not None:
                        packages = list_packages(cli, sdk)
                        self.queue.put(("packages", token, packages))
                except Exception as exc:  # noqa: BLE001 - reported in the UI
                    self.queue.put(("log", f"refresh failed: {exc}"))
                self.queue.put(
                    ("finished", len(ids) - len(failures), failures, cancelled)
                )

        def _install_one(
            self, package_id: str, cli: Path | None, sdk: Path
        ) -> tuple[bool, str]:
            if cli is None:
                return False, "android CLI not found"
            command = cli_command(cli, sdk, ["sdk", "install", package_id])
            self.queue.put(("log", "$ " + shlex.join(command)))
            returncode, errors = self._stream(command, strict=True)
            if self.cancel_event.is_set():
                return False, "cancelled"
            if returncode != 0:
                return False, f"exit {returncode}"
            if errors:
                return False, errors[0]
            return True, ""

        def _stream(self, command: list[str], strict: bool) -> tuple[int, list[str]]:
            try:
                proc = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    env=cli_env(),
                    start_new_session=True,
                )
            except OSError as exc:
                self.queue.put(("log", f"cannot run {command[0]}: {exc}"))
                return 127, [str(exc)]

            with self._proc_lock:
                self._proc = proc
            errors: list[str] = []
            returncode = 127
            try:
                assert proc.stdout is not None
                for raw in proc.stdout:
                    for line in raw.replace("\r", "\n").splitlines():
                        line = line.rstrip()
                        if not line:
                            continue
                        self.queue.put(("log", "  " + line))
                        if FATAL_RE.search(line) or (strict and WARN_RE.search(line)):
                            errors.append(line.strip())
                returncode = proc.wait()
            except Exception as exc:  # noqa: BLE001 - keep the worker alive
                self.queue.put(("log", f"stream error: {exc}"))
            finally:
                with self._proc_lock:
                    self._proc = None
            return returncode, errors

        def cancel(self) -> None:
            if not self.busy:
                return
            self.cancel_event.set()
            self.cancel_button.set_sensitive(False)
            self.progress_label.set_text("Cancelling…")
            with self._proc_lock:
                proc = self._proc
            if proc is not None:
                _signal_group(proc, signal.SIGTERM)
                GLib.timeout_add(2500, self._force_kill, proc)

        @staticmethod
        def _force_kill(proc: subprocess.Popen) -> bool:
            if proc.poll() is None:
                _signal_group(proc, signal.SIGKILL)
            return False

        # -- update all ----------------------------------------------------

        def _confirm_update_all(self) -> None:
            if self.busy or self.loading:
                return
            if self.cli is None:
                self._onboard()
                return
            if self.sdk.exists() and not os.access(self.sdk, os.W_OK):
                self._toast(f"{self.sdk} is not writable")
                return
            dialog = Adw.AlertDialog(
                heading="Update installed packages?",
                body=(
                    "Runs `android sdk update` for everything already installed. "
                    "Packages installed by the old script may be re-downloaded once."
                ),
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("update", "Update")
            dialog.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_close_response("cancel")
            dialog.connect("response", self._on_update_response)
            dialog.present(self)

        def _on_update_response(self, _dialog: Adw.AlertDialog, response: str) -> None:
            if response != "update":
                return
            assert self.cli is not None
            self.cancel_event.clear()
            self.log_buffer.set_text("")
            self.log_revealer.set_reveal_child(True)
            self.log_toggle.set_active(True)
            self._set_busy(True)
            self._start_pulse()
            self.progress_label.set_text("android sdk update")
            threading.Thread(target=self._update_worker, daemon=True).start()

        def _update_worker(self) -> None:
            token = self._catalog_token
            cli, sdk = self.cli, self.sdk
            failures: list[tuple[str, str]] = []
            cancelled = False
            try:
                if cli is None:
                    failures.append(("update", "android CLI not found"))
                else:
                    command = cli_command(cli, sdk, ["sdk", "update"])
                    self.queue.put(("log", "$ " + shlex.join(command)))
                    returncode, errors = self._stream(command, strict=False)
                    cancelled = self.cancel_event.is_set()
                    if not cancelled and (returncode != 0 or errors):
                        failures.append(
                            ("update", errors[0] if errors else f"exit {returncode}")
                        )
            except Exception as exc:  # noqa: BLE001 - never leave the UI stuck
                self.queue.put(("log", f"error: {exc}"))
                failures.append(("update", str(exc)))
            finally:
                try:
                    if cli is not None:
                        packages = list_packages(cli, sdk)
                        self.queue.put(("packages", token, packages))
                except Exception as exc:  # noqa: BLE001 - reported in the UI
                    self.queue.put(("log", f"refresh failed: {exc}"))
                self.queue.put(("finished", 0 if failures else 1, failures, cancelled))

        # -- logging / queue ----------------------------------------------

        def _append_log(self, text: str) -> None:
            end = self.log_buffer.get_end_iter()
            self.log_buffer.insert(end, text + "\n")
            self.log_view.scroll_to_iter(self.log_buffer.get_end_iter(), 0.0, False, 0, 0)

        def _pump(self) -> bool:
            try:
                while True:
                    self._handle(self.queue.get_nowait())
            except queue.Empty:
                pass
            return True

        def _handle(self, message: tuple) -> None:
            kind = message[0]
            if kind == "log":
                self._append_log(message[1])
            elif kind == "info":
                token, info = message[1], message[2]
                if token != self._catalog_token:
                    return
                self.info = info
                self._update_sdk_status()
            elif kind == "packages":
                token, packages = message[1], message[2]
                if token != self._catalog_token:
                    return
                self._apply_packages(packages)
            elif kind == "refresh_error":
                token, detail = message[1], message[2]
                if token != self._catalog_token:
                    return
                self.loading = False
                self._update_spinner()
                self._append_log(f"error: {detail}")
                self.status_label.set_text("Could not read the package catalog")
                self._toast("Could not read the package catalog; see the log")
                if self.on_loaded is not None:
                    self.on_loaded(0, 0)
            elif kind == "progress":
                done, total, package_id = message[1], message[2], message[3]
                if total:
                    self.progress.set_fraction(done / total)
                    self.progress_label.set_text(f"{done} / {total} · {package_id}")
                else:
                    self.progress_label.set_text(package_id)
            elif kind == "pkg_done":
                _done, _total, package_id, ok, detail = message[1:]
                if ok:
                    self._append_log(f"  ok: {package_id}")
                else:
                    self._append_log(f"  failed: {package_id}: {detail}")
            elif kind == "finished":
                _ok_count, failures, cancelled = message[1], message[2], message[3]
                self._set_busy(False)
                self._stop_pulse()
                if cancelled:
                    self.progress_label.set_text("Cancelled")
                    self._toast("Install cancelled")
                else:
                    self.progress.set_fraction(1.0)
                    self.progress_label.set_text("Done")
                    if failures:
                        self._show_failures(failures)
                    else:
                        self._toast("Packages installed")
            elif kind == "no_cli":
                self.loading = False
                self._update_spinner()
                self._onboard()

        # -- busy / spinner ------------------------------------------------

        def _set_busy(self, busy: bool) -> None:
            self.busy = busy
            self.cancel_button.set_visible(busy)
            self.cancel_button.set_sensitive(True)
            self.sdk_entry.set_sensitive(not busy)
            self.refresh_button.set_sensitive(not busy)
            for name in ("refresh", "update-all", "write-env"):
                action = self.lookup_action(name)
                if action is not None:
                    action.set_enabled(not busy)
            self._update_spinner()
            self._update_install_button()

        def _update_spinner(self) -> None:
            active = self.busy or self.loading
            self.spinner.set_visible(active)
            if active:
                self.spinner.start()
            else:
                self.spinner.stop()

        def _pulse(self) -> bool:
            if not self.busy:
                self._pulse_source = None
                return False
            self.progress.pulse()
            return True

        def _start_pulse(self) -> None:
            if self._pulse_source is None:
                self._pulse_source = GLib.timeout_add(120, self._pulse)

        def _stop_pulse(self) -> None:
            if self._pulse_source is not None:
                GLib.source_remove(self._pulse_source)
                self._pulse_source = None

        # -- UI helpers ----------------------------------------------------

        def _on_log_toggled(self, button: Gtk.ToggleButton) -> None:
            self.log_revealer.set_reveal_child(button.get_active())

        def _toast(self, text: str) -> None:
            self.toast_overlay.add_toast(Adw.Toast(title=text))

        def _show_failures(self, failures: list[tuple[str, str]]) -> None:
            lines = [f"{package_id}: {detail}" for package_id, detail in failures[:12]]
            if len(failures) > 12:
                lines.append(f"… and {len(failures) - 12} more (see the log)")
            dialog = Adw.AlertDialog(
                heading=f"{len(failures)} package{'s' if len(failures) != 1 else ''} failed",
                body="\n".join(lines),
            )
            dialog.add_response("close", "Close")
            dialog.set_close_response("close")
            dialog.present(self)

        # -- SDK path ------------------------------------------------------

        def _update_sdk_status(self) -> None:
            reported = self.info.get("sdk")
            cli_version = self.info.get("version") or self.info.get("launcher_version")
            if self.cli is None:
                self.sdk_status.set_text("android CLI not found")
                self._set_status_class("warning")
                self.sdk_status.set_tooltip_text(None)
                return

            self.sdk_status.set_tooltip_text(
                f"CLI: {self.cli}" + (f"\nVersion: {cli_version}" if cli_version else "")
            )
            if not reported:
                self.sdk_status.set_text(f"CLI {self.cli} · android info unavailable")
                self._set_status_class("dim-label")
                return
            matches = self._same_path(Path(reported), self.sdk)
            text = f"android info reports {reported}"
            if not matches:
                text += f" · does not match {self.sdk}"
            if not self.sdk.is_dir():
                text += " · directory does not exist yet"
            if cli_version:
                text += f" · CLI {cli_version}"
            self.sdk_status.set_text(text)
            self._set_status_class("" if matches else "warning")

        def _set_status_class(self, css_class: str) -> None:
            for candidate in ("dim-label", "warning", "success"):
                self.sdk_status.remove_css_class(candidate)
            if css_class:
                self.sdk_status.add_css_class(css_class)

        @staticmethod
        def _same_path(left: Path, right: Path) -> bool:
            try:
                return left.expanduser().resolve() == right.expanduser().resolve()
            except OSError:
                return left.expanduser() == right.expanduser()

        def _on_sdk_entry(self, entry: Gtk.Entry) -> None:
            text = entry.get_text().strip()
            if not text:
                entry.set_text(str(self.sdk))
                return
            self._apply_sdk(Path(text).expanduser())

        def _apply_sdk(self, path: Path) -> None:
            if not path.exists():
                dialog = Adw.AlertDialog(
                    heading="Create this directory?",
                    body=f"{path} does not exist. The android CLI will create it when installing.",
                )
                dialog.add_response("cancel", "Cancel")
                dialog.add_response("create", "Create")
                dialog.set_response_appearance("create", Adw.ResponseAppearance.SUGGESTED)
                dialog.set_close_response("cancel")
                dialog.connect("response", self._on_create_sdk_response, path)
                dialog.present(self)
                return
            if not path.is_dir():
                self._toast("That path is not a directory")
                self.sdk_entry.set_text(str(self.sdk))
                return
            self._set_sdk(path)

        def _on_create_sdk_response(
            self, _dialog: Adw.AlertDialog, response: str, path: Path
        ) -> None:
            if response != "create":
                self.sdk_entry.set_text(str(self.sdk))
                return
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._toast(f"Cannot create: {exc}")
                self.sdk_entry.set_text(str(self.sdk))
                return
            self._set_sdk(path)

        def _set_sdk(self, path: Path, refresh: bool = True) -> None:
            self.sdk = path.expanduser()
            try:
                self.sdk = self.sdk.resolve()
            except OSError:
                pass
            self.sdk_entry.set_text(str(self.sdk))
            self.config["sdk"] = str(self.sdk)

            if self.cli is None:
                candidates = [self.sdk / "cmdline-tools/latest/bin/android"]
                candidates.extend(sorted(self.sdk.glob("cmdline-tools/*/bin/android"), reverse=True))
                for candidate in candidates:
                    if candidate.is_file() and os.access(candidate, os.X_OK):
                        self.cli = candidate
                        self.config["cli"] = str(candidate)
                        break
            save_config(self.config)

            self.packages = {}
            self.available_ids = set()
            self.installed_ids = set()
            self.selection.clear()
            self.info = {}
            self.first_load = True
            self._populate_loading()
            self._populate_all()
            self.selection_changed()
            self._update_sdk_status()
            if refresh:
                self.refresh()

        def _choose_sdk_folder(self) -> None:
            dialog = Gtk.FileDialog(title="Choose the Android SDK root")
            dialog.select_folder(self, None, self._on_sdk_folder_chosen)

        def _on_sdk_folder_chosen(
            self, dialog: Gtk.FileDialog, result
        ) -> None:
            try:
                gfile = dialog.select_folder_finish(result)
            except GLib.Error:
                return
            if gfile is None:
                return
            path = gfile.get_path()
            if path:
                self._apply_sdk(Path(path))

        # -- CLI selection -------------------------------------------------

        def _onboard(self) -> None:
            candidates = find_cli_candidates(
                self.config.get("cli") if isinstance(self.config, dict) else None
            )
            if candidates:
                body = "Found:\n" + "\n".join(f"• {path}" for path in candidates[:6])
            else:
                body = (
                    "The android executable was not found. Install the Android "
                    "command-line tools, or point this app at an existing binary."
                )
            dialog = Adw.AlertDialog(heading="Android CLI not found", body=body)
            dialog.set_content_width(640)
            dialog.add_response("quit", "Quit")
            dialog.add_response("sdk", "Choose SDK folder…")
            dialog.add_response("cli", "Choose android binary…")
            dialog.set_response_appearance("cli", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_close_response("quit")
            dialog.connect("response", self._on_onboard_response)
            dialog.present(self)

        def _on_onboard_response(self, dialog: Adw.AlertDialog, response: str) -> None:
            dialog.close()
            if response == "quit":
                application = self.get_application()
                if application is not None:
                    application.quit()
            elif response == "sdk":
                self._choose_sdk_folder()
            elif response == "cli":
                self._choose_cli()

        def _choose_cli(self) -> None:
            dialog = Gtk.FileDialog(title="Choose the android executable")
            dialog.open(self, None, self._on_cli_chosen)

        def _on_cli_chosen(self, dialog: Gtk.FileDialog, result) -> None:
            try:
                gfile = dialog.open_finish(result)
            except GLib.Error:
                return
            if gfile is None:
                return
            path = gfile.get_path()
            if not path:
                return
            cli = Path(path)
            if not os.access(cli, os.X_OK):
                self._toast("That file is not executable")
                return
            self.cli = cli
            self.config["cli"] = str(cli)
            save_config(self.config)
            derived = sdk_from_cli(cli)
            if derived is not None and not self.sdk.is_dir():
                self._set_sdk(derived, refresh=False)
            self._update_sdk_status()
            self.refresh()

        # -- details -------------------------------------------------------

        def _show_about(self) -> None:
            about = Adw.AboutDialog(
                application_name=APP_NAME,
                application_icon="applications-development-symbolic",
                version=APP_VERSION,
                developer_name="minervarr",
                comments=(
                    "GTK front-end for Google's android command-line tool. "
                    "Installs SDK packages and verifies the result through the CLI."
                ),
            )
            about.present(self)

        def _exports_text(self) -> str:
            return env_script(self.sdk, default_ndk_version(self.packages)).strip()

        def _show_details(self) -> None:
            dialog = Adw.Dialog(title="SDK details")
            dialog.set_content_width(680)
            dialog.set_content_height(700)

            toolbar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.set_show_end_title_buttons(False)
            header.set_title_widget(Adw.WindowTitle(title="SDK details"))
            close = Gtk.Button(icon_name="window-close-symbolic")
            close.connect("clicked", lambda *_: dialog.close())
            header.pack_end(close)
            toolbar.add_top_bar(header)

            groups: list[Adw.PreferencesGroup] = []

            environment = Adw.PreferencesGroup(title="Environment")
            environment.add(self._detail_row("SDK root", str(self.sdk)))
            environment.add(
                self._detail_row("android CLI", str(self.cli) if self.cli else "not found")
            )
            environment.add(
                self._detail_row(
                    "CLI version",
                    self.info.get("version") or self.info.get("launcher_version") or "unknown",
                )
            )
            reported = self.info.get("sdk")
            if reported:
                status = "match" if self._same_path(Path(reported), self.sdk) else "mismatch"
                environment.add(self._detail_row("android info", f"{reported} ({status})"))

            writable = (
                "yes" if self.sdk.is_dir() and os.access(self.sdk, os.W_OK) else "no"
            )
            environment.add(self._detail_row("Writable", writable))
            groups.append(environment)

            licenses = Adw.PreferencesGroup(title="Licenses")
            license_path = self.sdk / LICENSE_FILE
            if license_path.is_file():
                try:
                    digest = license_path.read_text(encoding="utf-8").strip()
                except OSError:
                    digest = ""
                subtitle = f"{license_path}" + (f" · sha1 {digest[:12]}…" if digest else "")
                licenses.add(self._detail_row("android-sdk-license", subtitle))
            else:
                licenses.add(
                    self._detail_row(
                        "android-sdk-license",
                        f"missing · the next install writes {license_path}",
                    )
                )
            groups.append(licenses)

            exports = Adw.PreferencesGroup(title="Environment variables")
            export_row = Adw.ActionRow(title="Shell exports")
            export_label = Gtk.Label(label=self._exports_text(), xalign=0.0, selectable=True)
            export_label.add_css_class("monospace")
            export_label.set_wrap(True)
            export_label.set_max_width_chars(64)
            export_row.set_child(export_label)
            copy = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER)
            copy.add_css_class("flat")
            copy.set_tooltip_text("Copy")
            copy.connect("clicked", lambda *_: self._copy_exports())
            export_row.add_suffix(copy)
            exports.add(export_row)
            groups.append(exports)

            installed = Adw.PreferencesGroup(
                title=f"Installed packages ({len(self.installed_ids)})"
            )
            if not self.installed_ids:
                installed.add(Adw.ActionRow(title="No packages installed in this SDK"))
            else:
                for package in sorted(
                    (item for item in self.packages.values() if item.installed),
                    key=lambda item: item.id,
                ):
                    local = package.installed_version or "version unknown"
                    installed.add(
                        self._detail_row(
                            package.id,
                            f"installed {local} · latest {package.version or '—'}",
                        )
                    )
            groups.append(installed)

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
            box.set_margin_top(18)
            box.set_margin_bottom(18)
            box.set_margin_start(12)
            box.set_margin_end(12)
            for group in groups:
                box.append(group)

            clamp = Adw.Clamp()
            clamp.set_maximum_size(680)
            clamp.set_tightening_threshold(600)
            clamp.set_child(box)

            scroll = Gtk.ScrolledWindow(vexpand=True)
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_child(clamp)

            toolbar.set_content(scroll)
            dialog.set_child(toolbar)
            dialog.present(self)

        @staticmethod
        def _detail_row(title: str, subtitle: str) -> Adw.ActionRow:
            row = Adw.ActionRow(title=title, subtitle=subtitle)
            row.set_subtitle_lines(3)
            return row

        @staticmethod
        def _preview_frame(text: str) -> Gtk.Frame:
            label = Gtk.Label(label=text, xalign=0.0, selectable=True)
            label.add_css_class("monospace")
            label.set_wrap(True)
            label.set_max_width_chars(72)
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            scroll.set_max_content_height(220)
            scroll.set_propagate_natural_height(True)
            scroll.set_child(label)
            frame = Gtk.Frame()
            frame.set_child(scroll)
            return frame

        def _copy_exports(self) -> None:
            display = Gdk.Display.get_default()
            if display is None:
                return
            display.get_clipboard().set(self._exports_text())
            self._toast("Exports copied")

        # -- env.sh --------------------------------------------------------

        def _confirm_write_env(self) -> None:
            if self.busy:
                return
            target = self.sdk / "env.sh"
            content = env_script(self.sdk, default_ndk_version(self.packages))
            frame = self._preview_frame(content.rstrip())

            dialog = Adw.AlertDialog(
                heading="Write env.sh?",
                body=f"{target}" + (" will be overwritten." if target.exists() else " will be created."),
            )
            dialog.set_extra_child(frame)
            dialog.set_content_width(640)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("write", "Write")
            dialog.set_response_appearance("write", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_close_response("cancel")
            dialog.connect("response", self._on_write_env_response, target, content)
            dialog.present(self)

        def _on_write_env_response(
            self,
            _dialog: Adw.AlertDialog,
            response: str,
            target: Path,
            content: str,
        ) -> None:
            if response != "write":
                return
            try:
                target.write_text(content, encoding="utf-8")
            except OSError as exc:
                self._toast(f"Cannot write {target}: {exc}")
                return
            self._toast(f"Wrote {target}")

    class SdkApplication(Adw.Application):
        def __init__(
            self,
            sdk: Path | None = None,
            cli: Path | None = None,
            smoke_test: bool = False,
        ) -> None:
            super().__init__(application_id=APP_ID)
            self.initial_sdk = sdk
            self.initial_cli = cli
            self.smoke_test = smoke_test
            self.window: SdkWindow | None = None

        def do_activate(self) -> None:  # noqa: N802 - GObject vfunc
            if self.window is None:
                self.window = SdkWindow(
                    application=self,
                    sdk=self.initial_sdk,
                    cli=self.initial_cli,
                )
                if self.smoke_test:
                    self.window.on_loaded = self._smoke_finished
                    GLib.timeout_add_seconds(20, self._smoke_timeout)
            self.window.present()

        def _smoke_finished(self, available: int, installed: int) -> None:
            print(f"smoke: {available} packages, {installed} installed", flush=True)
            self.quit()

        def _smoke_timeout(self) -> bool:
            print("smoke: timed out waiting for the catalog", flush=True)
            self.quit()
            return False


# --------------------------------------------------------------------------- #
# Self-test
# --------------------------------------------------------------------------- #

SAMPLE = """Installed packages:
  build-tools/36.0.0                                                                      unknown              ->        36.0.0         Android SDK Build-Tools 36
  cmdline-tools/latest                                                                    unknown              ->        23.0.0         Android SDK Command-line Tools (latest)
  platforms/android-36                                                                    2.0.0                                         Android SDK Platform 36
Available packages:
  build-tools/36.1.0                                                                      36.1.0                                        Android SDK Build-Tools 36.1
  build-tools/37.0.0                                                                      37.0.0                                        Android SDK Build-Tools 37
  build-tools/37.0.0-rc1                                                                  37.0.0-rc.1                                   Android SDK Build-Tools 37 RC
  emulator                                                                                37.2.12                                       Android Emulator
  ndk/30.0.16248370                                                                       30.0.16248370                                 NDK (Side by side) 30.0.16248370
  platforms/android-37.2                                                                  1.0.0                                         Android SDK Platform 37.2
  system-images/android-37.2/google_apis/x86_64                                          8.0.0                                         Google APIs Intel x86_64 Atom System Image
  system-images/android-37.2/google_apis/arm64-v8a                                       8.0.0                                         Google APIs ARM 64 v8a System Image
  system-images/android-37.2/google_apis_playstore/x86_64                                8.0.0                                         Google Play Intel x86_64 Atom System Image
"""


def self_test() -> int:
    packages = parse_list_output(SAMPLE)
    errors: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    check(len(packages) == 12, f"expected 12 packages, got {len(packages)}")
    build_tools = packages.get("build-tools/36.0.0")
    check(build_tools is not None and build_tools.installed, "build-tools/36.0.0 not installed")
    if build_tools:
        check(build_tools.installed_version == "", "unknown local version should be empty")
        check(build_tools.version == "36.0.0", "latest version parsed from the arrow")
    platform = packages.get("platforms/android-36")
    check(platform is not None and platform.installed_version == "2.0.0", "platform local version")
    check(
        platform is not None and platform.version == "2.0.0",
        "platform version for a row without an arrow",
    )
    check(
        platform is not None and platform.description == "Android SDK Platform 36",
        "platform description for a row without an arrow",
    )
    check(packages["emulator"].family == "emulator", "family parsing")

    stable_platforms = stable_ids(packages, "platforms")
    check(
        stable_platforms == ["platforms/android-37.2", "platforms/android-36"],
        f"platform order: {stable_platforms}",
    )
    stable_build_tools = stable_ids(packages, "build-tools")
    check(
        stable_build_tools[:2] == ["build-tools/37.0.0", "build-tools/36.1.0"],
        f"build-tools order: {stable_build_tools}",
    )
    check(
        not any("rc" in package_id for package_id in stable_build_tools),
        "release candidates leaked through the stable filter",
    )
    check(
        stable_ids(packages, "ndk") == ["ndk/30.0.16248370"],
        "ndk ordering",
    )

    parts = system_image_parts("system-images/android-37.2/google_apis/x86_64")
    check(parts == ("android-37.2", "google_apis", "x86_64"), "system image parsing")
    check(system_image_parts("system-images/android-37.2") is None, "short id rejected")

    script = env_script(Path("/tmp/sdk with space"), "30.0.16248370")
    check(
        "export ANDROID_HOME='/tmp/sdk with space'" in script,
        "env script quoting",
    )
    check("ANDROID_NDK_HOME" in script, "ndk export")

    info = parse_info("sdk: /home/user/Android/Sdk\nversion: 1.0.1\n")
    check(info.get("sdk") == "/home/user/Android/Sdk", "info parsing")

    empty = parse_list_output(
        "Installed packages:\n"
        "  (no installed packages)\n"
        "Available packages:\n"
        "  emulator    37.2.12    Android Emulator\n"
    )
    check(len(empty) == 1, f"placeholder row parsed as a package: {list(empty)}")
    check("emulator" in empty and not empty["emulator"].installed, "empty section parse")

    if errors:
        for message in errors:
            print(f"FAIL: {message}", file=sys.stderr)
        return 1
    print(
        f"self-test ok: {len(packages)} packages, "
        f"{len(stable_platforms)} stable platforms, "
        f"{len(stable_build_tools)} stable build-tools"
    )
    return 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="GTK front-end for the Android 'android' command-line tool.",
        epilog=(
            "The SDK root and CLI path are remembered in "
            f"{CONFIG_FILE}. Every call uses `android --sdk <PATH>`."
        ),
    )
    parser.add_argument("--sdk", metavar="PATH", help="Android SDK root")
    parser.add_argument("--cli", metavar="PATH", help="path to the android executable")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run parser checks without opening a window",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="open the window, wait for the catalog, print counts and quit",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.self_test:
        return self_test()

    if not HAVE_GTK:
        print(
            "error: GTK 4 and libadwaita are required: "
            f"{GTK_IMPORT_ERROR}\n"
            "on Arch: pacman -S python-gobject gtk4 libadwaita",
            file=sys.stderr,
        )
        return 2

    sdk = Path(args.sdk).expanduser().resolve() if args.sdk else None
    cli = Path(args.cli).expanduser().resolve() if args.cli else None
    application = SdkApplication(sdk=sdk, cli=cli, smoke_test=args.smoke_test)
    return application.run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
