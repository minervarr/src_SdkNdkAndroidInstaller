#!/usr/bin/env python3
"""Install Android SDK components straight from Google's repository.

No AUR, no sdkmanager, no Java. Everything is resolved from Google's own
manifest (repository2-3.xml) and verified against the SHA-1 it publishes.

Usage:
    ./android_sdk_setup.py                 # cmdline-tools, platform-tools,
                                           # platforms;android-36, build-tools;36.0.0, NDK
    ./android_sdk_setup.py --list
    ./android_sdk_setup.py --api 37.2 --ndk r29
    ./android_sdk_setup.py --ndk none --build-tools none
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

REPO_URL = "https://dl.google.com/android/repository/repository2-3.xml"
REPO_BASE = "https://dl.google.com/android/repository/"
UA = "android-sdk-setup/1.0 (+stdlib urllib)"
MANIFEST_TTL = 24 * 3600
CHUNK = 1 << 20

DEFAULT_PLATFORM = "android-36"
DEFAULT_BUILD_TOOLS = "36.0.0"

# AGP 9.x requires JDK 17+; Gradle 9.8 runs on JVM 17-27. 21 is the LTS that
# sits inside every supported combination.
MIN_JAVA = 17
MAX_JAVA = 27
RECOMMENDED_JAVA = 21

# Detected by looking for these files inside an installed directory.
MARKERS = {
    "cmdline-tools": "bin/sdkmanager",
    "platform-tools": "adb",
    "build-tools": "aapt2",
    "platforms": "android.jar",
    "ndk": "ndk-build",
}

UNSTABLE = re.compile(r"-(alpha|beta|rc|canary|preview|dev)\d*", re.IGNORECASE)


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GiB"


def host_arch() -> str | None:
    machine = platform.machine().lower()
    return {"x86_64": "x64", "amd64": "x64", "aarch64": "aarch64", "arm64": "aarch64"}.get(machine)


class DownloadError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #

@dataclass
class Archive:
    path: str          # e.g. "ndk;30.0.16248370"
    version: str       # e.g. "30.0.16248370"
    url: str           # absolute
    size: int
    sha1: str


def fetch_manifest(cache: Path, refresh: bool = False) -> ET.Element:
    cache.parent.mkdir(parents=True, exist_ok=True)
    fresh = cache.is_file() and (time.time() - cache.stat().st_mtime) < MANIFEST_TTL
    if refresh or not fresh:
        part = cache.with_name(cache.name + ".part")
        print(f"manifest: fetching {REPO_URL}")
        with urllib.request.urlopen(urllib.request.Request(REPO_URL, headers={"User-Agent": UA}), timeout=60) as r:
            part.write_bytes(r.read())
        part.replace(cache)
    return ET.parse(cache).getroot()


def load_archives(root: ET.Element) -> dict[str, Archive]:
    """All linux packages in the manifest, keyed by package path."""
    arch = host_arch()
    out: dict[str, Archive] = {}
    for pkg in root.findall("remotePackage"):
        if pkg.get("obsolete") == "true":
            continue
        path = pkg.get("path")
        for entry in pkg.findall("archives/archive"):
            os_ = entry.findtext("host-os")
            if os_ not in (None, "linux"):
                continue
            entry_arch = entry.findtext("host-arch")
            if entry_arch and arch and entry_arch != arch:
                continue
            complete = entry.find("complete")
            if complete is None:
                continue
            url = complete.findtext("url")
            checksum = complete.find("checksum")
            if not url or checksum is None or checksum.get("type") != "sha1":
                continue
            out[path] = Archive(
                path=path,
                version=path.split(";", 1)[1] if ";" in path else path,
                url=REPO_BASE + url,
                size=int(complete.findtext("size") or 0),
                sha1=(checksum.text or "").strip(),
            )
            break
    return out


def sort_key(version: str) -> tuple:
    parts = re.split(r"[.-]", version)
    return tuple(int(p) if p.isdigit() else -1 for p in parts)


def is_stable(archive: Archive) -> bool:
    # Pre-release markers live in the version for platforms and in the file
    # name for the NDK (ndk;30.0.16138531 -> android-ndk-r30-beta3-linux.zip).
    return not UNSTABLE.search(archive.version) and not UNSTABLE.search(archive.url)


def family(pkgs: dict[str, Archive], prefix: str) -> list[Archive]:
    """Stable releases for one package family, newest first."""
    return sorted(
        (a for p, a in pkgs.items()
         if p.startswith(prefix) and p != prefix + "latest" and is_stable(a)),
        key=lambda a: sort_key(a.version),
        reverse=True,
    )


def resolve(pkgs: dict[str, Archive], prefix: str, want: str | None) -> Archive | None:
    if want == "none":
        return None
    if want in (None, "latest"):
        alias = pkgs.get(prefix + "latest")
        if alias is not None:
            return alias
        candidates = family(pkgs, prefix)
        if not candidates:
            raise SystemExit(f"error: no {prefix.rstrip(';')} package in manifest")
        return candidates[0]

    want = want.strip()
    if prefix == "platforms;" and want.isdigit():
        want = "android-" + want
    if prefix == "ndk;" and re.fullmatch(r"r\d+[a-z]?", want):
        for archive in pkgs.values():
            if archive.path.startswith(prefix) and f"-{want}-linux" in archive.url:
                return archive
        raise SystemExit(f"error: no NDK release named {want}")

    archive = pkgs.get(prefix + want)
    if archive is None:
        available = ", ".join(a.version for a in family(pkgs, prefix)[:12])
        raise SystemExit(f"error: {prefix + want} not in manifest\navailable: {available}")
    return archive


# --------------------------------------------------------------------------- #
# Download
# --------------------------------------------------------------------------- #

def sha1_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _progress(done: int, total: int, started: float) -> None:
    if not sys.stderr.isatty():
        return
    elapsed = max(time.time() - started, 1e-6)
    rate = done / elapsed
    if total:
        pct = f"{done * 100 / total:5.1f}%"
        size = f"{human(done)} / {human(total)}"
    else:
        pct, size = "     ", human(done)
    sys.stderr.write(f"\r  {pct}  {size}  {human(rate)}/s   ")
    sys.stderr.flush()


def download(url: str, dest: Path, sha1: str, size: int, force: bool = False) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not force and dest.is_file() and sha1_file(dest) == sha1:
        print(f"  cached  {dest.name}")
        return dest

    part = dest.with_name(dest.name + ".part")
    if force and part.exists():
        part.unlink()

    started = time.time()
    for attempt in range(1, 6):
        have = part.stat().st_size if part.is_file() else 0
        if size and have == size:
            break
        if size and have > size:
            part.unlink()
            have = 0
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        if have:
            request.add_header("Range", f"bytes={have}-")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                if have and response.status != 206:  # server ignored Range
                    have = 0
                total = size or (int(response.headers.get("Content-Length") or 0) + have)
                with part.open("ab" if have else "wb") as fh:
                    while chunk := response.read(CHUNK):
                        fh.write(chunk)
                        have += len(chunk)
                        _progress(have, total, started)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and size and part.is_file() and part.stat().st_size == size:
                break
            if attempt == 5:
                raise DownloadError(f"{url}: HTTP {exc.code}") from exc
            print(f"\n  retry {attempt}/5 after HTTP {exc.code}")
            time.sleep(2 * attempt)
            continue
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, OSError) as exc:
            if attempt == 5:
                raise DownloadError(f"{url}: {exc}") from exc
            print(f"\n  retry {attempt}/5 after {exc}")
            time.sleep(2 * attempt)
            continue
        if size and part.is_file() and part.stat().st_size < size:
            print(f"\n  short read ({human(part.stat().st_size)} of {human(size)}), resuming")
            continue
        break
    if sys.stderr.isatty():
        sys.stderr.write("\r" + " " * 72 + "\r")

    actual = sha1_file(part)
    if sha1 and actual != sha1:
        part.unlink()
        raise DownloadError(f"{dest.name}: sha1 mismatch (expected {sha1}, got {actual})")
    part.replace(dest)
    print(f"  saved   {dest.name}  ({human(dest.stat().st_size)}, sha1 ok)")
    return dest


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #

def _unzip(archive: Path, target: Path) -> None:
    if shutil.which("unzip"):
        cmd = ["unzip", "-q", "-o", str(archive), "-d", str(target)]
    elif shutil.which("bsdtar"):
        cmd = ["bsdtar", "-xf", str(archive), "-C", str(target)]
    else:
        raise SystemExit("error: need `unzip` or `bsdtar` to extract (zipfile would break NDK symlinks)")
    subprocess.run(cmd, check=True)


def install(archive: Path, dest: Path) -> None:
    """Extract to a staging dir next to dest, drop the single top-level dir, move into place."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}-", dir=dest.parent))
    try:
        _unzip(archive, staging)
        entries = [e for e in staging.iterdir() if e.name != "__MACOSX"]
        source = entries[0] if len(entries) == 1 and entries[0].is_dir() else staging
        if dest.exists():
            shutil.rmtree(dest) if dest.is_dir() else dest.unlink()
        source.replace(dest)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Plan
# --------------------------------------------------------------------------- #

@dataclass
class Step:
    kind: str
    dest: Path
    archive: Archive


def build_plan(args, pkgs) -> list[Step]:
    home = Path(args.home).expanduser()
    plan: list[Step] = []

    tools = resolve(pkgs, "cmdline-tools;", args.tools)
    if tools:
        plan.append(Step("cmdline-tools", home / "cmdline-tools" / "latest", tools))

    if not args.no_platform_tools:
        pt = resolve(pkgs, "platform-tools", None)
        if pt:
            plan.append(Step("platform-tools", home / "platform-tools", pt))

    plat_version = f"android-{args.api}" if args.api else (args.platform or DEFAULT_PLATFORM)
    plat = resolve(pkgs, "platforms;", plat_version)
    if plat:
        plan.append(Step("platforms", home / "platforms" / plat.version, plat))

    bt = resolve(pkgs, "build-tools;", args.build_tools)
    if bt:
        plan.append(Step("build-tools", home / "build-tools" / bt.version, bt))

    ndk = resolve(pkgs, "ndk;", args.ndk)
    if ndk:
        plan.append(Step("ndk", home / "ndk" / ndk.version, ndk))

    return plan


def is_installed(step: Step) -> bool:
    return (step.dest / MARKERS[step.kind]).exists()


def write_env(home: Path, ndk_version: str | None) -> Path:
    env = home / "env.sh"
    lines = [
        "# Generated by android_sdk_setup.py",
        f'export ANDROID_HOME="{home}"',
        'export ANDROID_SDK_ROOT="$ANDROID_HOME"',
        'export PATH="$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH"',
    ]
    if ndk_version:
        lines.insert(3, f'export ANDROID_NDK_HOME="$ANDROID_HOME/ndk/{ndk_version}"')
        lines.insert(4, f'export ANDROID_NDK_ROOT="$ANDROID_NDK_HOME"')
    env.write_text("\n".join(lines) + "\n")
    return env


def java_details() -> tuple[str, int] | None:
    exe = shutil.which("java")
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return (exe, 0)
    match = re.search(r'version "(\d+)(?:\.(\d+))?', proc.stderr + proc.stdout)
    if not match:
        return (exe, 0)
    major = int(match.group(1))
    if major == 1:  # 1.8 -> 8
        major = int(match.group(2) or 0)
    return (exe, major)


def java_summary() -> None:
    """One-line status printed before anything is downloaded."""
    details = java_details()
    if details is None:
        print(f"java: not installed -> JDK {MIN_JAVA}+ required, JDK {RECOMMENDED_JAVA} recommended "
              f"(pacman -S jdk{RECOMMENDED_JAVA}-openjdk)")
        return
    exe, major = details
    ok = MIN_JAVA <= major <= MAX_JAVA
    print(f"java: {major or '?'} at {exe}{'' if ok else ' (unsupported, see the report at the end)'}")


def java_report() -> None:
    """sdkmanager/d8/apksigner are JAR wrappers; AGP 9.x requires JDK 17+."""
    print("\njava")
    details = java_details()
    if details is None:
        print(f"  not installed -> JDK {MIN_JAVA}+ required, JDK {RECOMMENDED_JAVA} recommended")
        print("  sdkmanager, avdmanager, d8 and apksigner are JAR wrappers and need a JDK.")
        print("  adb, aapt2, clang and ndk-build do not.")
        print(f"  install: pacman -S jdk{RECOMMENDED_JAVA}-openjdk")
        return

    exe, major = details
    ok = MIN_JAVA <= major <= MAX_JAVA
    print(f"  {exe} -> Java {major or '?'} ({'ok' if ok else 'unsupported'})")
    if not major:
        print("  could not parse the version; run `java -version` yourself")
    elif major < MIN_JAVA:
        print(f"  the Android Gradle plugin needs JDK {MIN_JAVA}+, so sdkmanager, d8 and apksigner fail.")
        print(f"  install: pacman -S jdk{RECOMMENDED_JAVA}-openjdk")
    elif major > MAX_JAVA:
        print(f"  Gradle runs on JVM {MIN_JAVA}-{MAX_JAVA}; Java {major} is past the supported range.")
        print(f"  AGP is only tested up to JDK {RECOMMENDED_JAVA}: pacman -S jdk{RECOMMENDED_JAVA}-openjdk")


def smoke_test(home: Path, ndk_version: str | None) -> None:
    checks: list[tuple[str, list[str]]] = []
    adb = home / "platform-tools" / "adb"
    if adb.exists():
        checks.append(("adb", [str(adb), "version"]))
    aapt2 = next(iter(sorted((home / "build-tools").glob("*/aapt2"), reverse=True)), None)
    if aapt2 and aapt2.exists():
        checks.append(("aapt2", [str(aapt2), "version"]))
    if ndk_version:
        prebuilt = home / "ndk" / ndk_version / "toolchains" / "llvm" / "prebuilt" / f"linux-{platform.machine().lower()}"
        clang = prebuilt / "bin" / "clang"
        if clang.exists():
            checks.append(("ndk clang", [str(clang), "--version"]))
    for label, cmd in checks:
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            first = (out.stdout or out.stderr).strip().splitlines()
            print(f"  {label:10} {first[0] if first else 'no output'}")
        except Exception as exc:  # noqa: BLE001 - smoke test must never abort the install
            print(f"  {label:10} FAILED: {exc}")


# --------------------------------------------------------------------------- #

def print_list(pkgs: dict[str, Archive]) -> None:
    for prefix, title in (
        ("cmdline-tools;", "command-line tools"),
        ("platform-tools", "platform-tools"),
        ("platforms;", "platforms"),
        ("build-tools;", "build-tools"),
        ("ndk;", "ndk"),
    ):
        items = family(pkgs, prefix)
        print(f"\n{title}")
        for archive in items[:8]:
            print(f"  {archive.version:<20} {human(archive.size):>9}  {archive.url.rsplit('/', 1)[-1]}")


JAVA_HELP = f"""
java:
  sdkmanager, avdmanager, d8 and apksigner are JAR wrappers. The Android Gradle
  plugin 9.x needs JDK {MIN_JAVA}+, and Gradle runs on JVM {MIN_JAVA}-{MAX_JAVA}. JDK {RECOMMENDED_JAVA} (LTS)
  is the safe choice:

      pacman -S jdk{RECOMMENDED_JAVA}-openjdk

  adb, aapt2, clang and ndk-build need no Java at all.
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     epilog=JAVA_HELP,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", default=os.environ.get("ANDROID_HOME") or "~/Android/Sdk",
                        help="install root (default: $ANDROID_HOME or ~/Android/Sdk)")
    parser.add_argument("--api", metavar="N", help="shortcut for --platform android-N")
    parser.add_argument("--platform", help=f"platforms; version (default: {DEFAULT_PLATFORM})")
    parser.add_argument("--build-tools", default=DEFAULT_BUILD_TOOLS, help=f"version or 'none' (default: {DEFAULT_BUILD_TOOLS})")
    parser.add_argument("--ndk", default="latest", help="version, rNN, 'latest' or 'none' (default: latest)")
    parser.add_argument("--tools", default="latest", help="cmdline-tools version or 'none' (default: latest)")
    parser.add_argument("--no-platform-tools", action="store_true", help="skip platform-tools (adb, fastboot)")
    parser.add_argument("--list", action="store_true", help="show available versions and exit")
    parser.add_argument("--force", action="store_true", help="re-download and re-extract")
    parser.add_argument("--dry-run", action="store_true", help="show the plan without downloading")
    parser.add_argument("--refresh", action="store_true", help="ignore the cached manifest")
    args = parser.parse_args()

    java_summary()

    home = Path(args.home).expanduser().resolve()
    cache = home.parent / "downloads"
    pkgs = load_archives(fetch_manifest(cache / "repository2-3.xml", args.refresh))

    if args.list:
        print_list(pkgs)
        return 0

    plan = build_plan(args, pkgs)
    if not plan:
        print("nothing to install")
        java_report()
        return 0

    print(f"target: {home}")
    for step in plan:
        state = "installed" if is_installed(step) and not args.force else "pending"
        print(f"  {step.kind:14} {step.dest.relative_to(home)!s:<28} {step.archive.version:<18} "
              f"{human(step.archive.size):>9}  {state}")

    if args.dry_run:
        for step in plan:
            print(f"\n{step.archive.url}\n  sha1 {step.archive.sha1}")
        return 0

    ndk_version = next((s.archive.version for s in plan if s.kind == "ndk"), None)
    if ndk_version is None:
        existing = sorted((home / "ndk").glob("*")) if (home / "ndk").is_dir() else []
        ndk_version = existing[-1].name if existing else None

    try:
        for step in plan:
            if is_installed(step) and not args.force:
                print(f"\n{step.kind}: already installed at {step.dest}")
                continue
            print(f"\n{step.kind} {step.archive.version}")
            zipped = download(step.archive.url, cache / step.archive.url.rsplit("/", 1)[-1],
                              step.archive.sha1, step.archive.size, args.force)
            install(zipped, step.dest)
            print(f"  -> {step.dest}")
    except (DownloadError, subprocess.CalledProcessError) as exc:
        print(f"\nerror: {exc}", file=sys.stderr)
        return 1

    env = write_env(home, ndk_version)
    print(f"\nenv: {env}")
    print("\nsmoke test")
    smoke_test(home, ndk_version)

    java_report()

    print("\nnext:")
    print(f"  echo 'source {env}' >> ~/.bashrc")
    return 0


if __name__ == "__main__":
    sys.exit(main())
