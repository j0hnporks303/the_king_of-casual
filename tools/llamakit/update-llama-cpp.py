#!/usr/bin/env python3
"""Install or update llama.cpp's official CUDA build in your home folder (no sudo needed).

  %(prog)s                  install the newest stable release
  %(prog)s --nightly        install the newest nightly build instead
  %(prog)s --build b12359   install one particular build
  %(prog)s --list           show the builds you have
  %(prog)s --use b12359     switch to a build you still have (to roll back)

Builds live in ~/.local/opt/llama.cpp/<build>/ and "current" points at the one in use.
~/.local/bin/llama-server and the other llama-* tools link through "current", so switching
builds never needs relinking. The newest builds are kept (3 by default) for rolling back.
A build is only switched to after it has shown it can see your NVIDIA GPU.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

OPT = Path.home() / ".local/opt/llama.cpp"
BIN = Path.home() / ".local/bin"
CURRENT = OPT / "current"
API = "https://api.github.com/repos/ggml-org/llama.cpp"
HEADERS = {"User-Agent": "llamakit-updater", "Accept": "application/vnd.github+json"}
ASSET_RE = re.compile(r"^(?P<kind>cudart-)?llama-(?P<tag>b\d+)-bin-ubuntu-cuda-(?P<cuda>\d+(?:\.\d+)*)-x64\.tar\.gz$")


def die(message: str):
    sys.exit(f"update-llama-cpp: {message}")


def say(message: str):
    print(message, flush=True)


def fetch(url: str, timeout: float = 30):
    return urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout)


def api(path: str):
    with fetch(API + path) as resp:
        return json.load(resp)


def driver_cuda() -> tuple[int, ...]:
    """The newest CUDA version the installed NVIDIA driver supports, e.g. (13, 5)."""
    try:
        out = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        die("nvidia-smi didn't run; is the NVIDIA driver installed?")
    match = re.search(r"CUDA (?:UMD )?Version:\s*(\d+(?:\.\d+)*)", out)  # newer drivers say "CUDA UMD Version"
    if not match:
        die("couldn't read the CUDA version from nvidia-smi")
    return version(match.group(1))


def version(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in text.split("."))


def build_number(tag: str) -> int:
    return int(tag.lstrip("b"))


def cuda_assets(release: dict, driver: tuple[int, ...]) -> tuple[dict, dict | None] | None:
    """The CUDA build (and its CUDA runtime bundle) best suited to this driver, or None."""
    builds, runtimes = {}, {}
    for asset in release.get("assets", []):
        match = ASSET_RE.match(asset["name"])
        if match:
            (runtimes if match["kind"] else builds)[version(match["cuda"])] = asset
    usable = sorted(v for v in builds if v <= driver)
    if not usable:
        return None
    best = usable[-1]
    return builds[best], runtimes.get(best)


def find_release(args) -> dict:
    if args.build:
        return api(f"/releases/tags/{args.build}")
    if args.nightly:
        for release in api("/releases?per_page=20"):
            if any(ASSET_RE.match(a["name"]) for a in release.get("assets", [])):
                return release
        die("no recent nightly build has a Linux CUDA download")
    latest = api("/releases/latest")
    if any(ASSET_RE.match(a["name"]) for a in latest.get("assets", [])):
        return latest
    # Stable releases (v1.0.0, ...) carry no binaries, only nightly-tag.txt naming the build they match.
    pointer = next((a for a in latest.get("assets", []) if a["name"] == "nightly-tag.txt"), None)
    if not pointer:
        die(f"the latest release ({latest['tag_name']}) has no Linux CUDA build; try --nightly")
    with fetch(pointer["browser_download_url"]) as resp:
        tag = resp.read().decode().strip()
    if not re.fullmatch(r"b\d+", tag):
        die(f"unexpected nightly-tag.txt in {latest['tag_name']}: {tag!r}")
    say(f"Latest stable release: {latest['tag_name']} (build {tag})")
    return api(f"/releases/tags/{tag}")


def download(asset: dict, folder: Path) -> Path:
    path = folder / asset["name"]
    digest = hashlib.sha256()
    size, done, shown = asset.get("size") or 0, 0, -1
    with fetch(asset["browser_download_url"], timeout=60) as resp, open(path, "wb") as out:
        while chunk := resp.read(1 << 20):
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            percent = done * 100 // size if size else 0
            if sys.stdout.isatty() and percent != shown:
                print(f"\r  {asset['name']}: {percent}% of {size / 1e6:.0f} MB", end="", flush=True)
                shown = percent
    if sys.stdout.isatty():
        print()
    expected = (asset.get("digest") or "").removeprefix("sha256:")
    if expected and digest.hexdigest() != expected:
        die(f"{asset['name']} doesn't match its published SHA-256 checksum; not installing it")
    say(f"  downloaded {asset['name']} ({done / 1e6:.0f} MB, " +
        ("checksum OK)" if expected else "no published checksum to compare)"))
    return path


def gpu_devices(binary: Path) -> list[str]:
    out = subprocess.run([str(binary), "--list-devices"], capture_output=True, text=True, timeout=60)
    listing = (out.stdout + out.stderr).split("Available devices:", 1)
    return [l.strip() for l in listing[1].splitlines() if re.match(r"\s+\S+: ", l)] if len(listing) == 2 else []


def server_version(binary: Path) -> str:
    out = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=60)
    match = re.search(r"version: (.+)", out.stdout + out.stderr)
    if out.returncode != 0 or not match:
        die(f"{binary} --version failed:\n{(out.stdout + out.stderr).strip()[-1500:]}")
    return match.group(1).strip()


def install(release: dict, driver: tuple[int, ...]) -> str:
    tag = release["tag_name"]
    assets = cuda_assets(release, driver)
    if not assets:
        die(f"{tag} has no Linux CUDA build your driver (CUDA {'.'.join(map(str, driver))}) can run")
    build, runtime = assets
    if (OPT / tag / "llama-server").exists():
        say(f"{tag} is already installed.")
        return tag
    cuda = ASSET_RE.match(build["name"])["cuda"]
    say(f"Installing llama.cpp {tag}, CUDA {cuda} build, into {OPT / tag}")
    OPT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".download-", dir=OPT) as tmp:
        tmp = Path(tmp)
        archives = [download(a, tmp) for a in (build, runtime) if a]
        staging = tmp / "unpacked"
        for archive in archives:
            with tarfile.open(archive) as tar:
                tar.extractall(staging, filter="data")
        servers = [p for p in staging.rglob("llama-server") if p.is_file()]
        if len(servers) != 1:
            die(f"expected one llama-server in the download, found {len(servers)}")
        root = servers[0].parent
        # The CUDA runtime bundle may unpack beside the build rather than into it.
        for lib in list(staging.rglob("lib*.so*")):
            if lib.parent != root and not (root / lib.name).exists():
                shutil.move(str(lib), root / lib.name)
        found = gpu_devices(root / "llama-server")
        if not any(d.startswith("CUDA") for d in found):
            die(f"{tag} can't see your NVIDIA GPU (devices: {', '.join(found) or 'none'}); keeping what you have")
        say(f"  {server_version(root / 'llama-server')}, sees {', '.join(found)}")
        shutil.rmtree(OPT / tag, ignore_errors=True)
        shutil.move(str(root), OPT / tag)
    return tag


def use(tag: str):
    if not (OPT / tag / "llama-server").exists():
        die(f"{tag} isn't installed; --list shows what is")
    temp_link = OPT / ".current.new"
    temp_link.unlink(missing_ok=True)
    temp_link.symlink_to(tag)
    os.replace(temp_link, CURRENT)
    link_tools()
    say(f"Now using {tag}: {BIN / 'llama-server'} -> {CURRENT / 'llama-server'}")


def link_tools():
    """Point ~/.local/bin/llama-* at the current build, without touching files that aren't ours."""
    BIN.mkdir(parents=True, exist_ok=True)
    ours = str(CURRENT) + "/"
    tools = {p.name for p in CURRENT.iterdir()
             if p.name.startswith("llama") and p.is_file() and os.access(p, os.X_OK) and ".so" not in p.name}
    for name in sorted(tools):
        link = BIN / name
        if link.is_symlink() and os.readlink(link).startswith(ours):
            continue
        if link.exists() or link.is_symlink():
            say(f"  left {link} alone: it isn't one of this script's links")
            continue
        link.symlink_to(CURRENT / name)
    for link in BIN.iterdir():  # tools a newer build dropped
        if link.is_symlink() and os.readlink(link).startswith(ours) and link.name not in tools:
            link.unlink()


def installed() -> list[str]:
    if not OPT.is_dir():
        return []
    return sorted((p.name for p in OPT.iterdir() if re.fullmatch(r"b\d+", p.name) and p.is_dir()), key=build_number)


def current_tag() -> str | None:
    return os.readlink(CURRENT) if CURRENT.is_symlink() else None


def prune(keep: int):
    builds, now = installed(), current_tag()
    for tag in builds[:-keep] if keep > 0 else []:
        if tag != now:
            shutil.rmtree(OPT / tag)
            say(f"  removed old build {tag}")


def main():
    prog = (os.environ.get("LLAMAKIT_PROG") or "llamakit") + " update"
    parser = argparse.ArgumentParser(prog=prog, description=__doc__.split("\n\n")[0],
                                     epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--nightly", action="store_true", help="newest nightly build instead of the newest stable release")
    which.add_argument("--build", metavar="bNNNN", help="install this build")
    which.add_argument("--use", metavar="bNNNN", help="switch to a build you already have")
    which.add_argument("--list", action="store_true", help="show the installed builds")
    parser.add_argument("--keep", type=int, default=3, help="how many builds to keep (default 3)")
    args = parser.parse_args()

    if args.list:
        now = current_tag()
        for tag in installed():
            print(f"{'*' if tag == now else ' '} {tag}  {server_version(OPT / tag / 'llama-server')}")
        if not installed():
            print(f"nothing installed in {OPT}")
        return
    if args.use:
        use(args.use)
        return
    tag = install(find_release(args), driver_cuda())
    use(tag)
    prune(args.keep)
    if shutil.which("llama-server") and Path(shutil.which("llama-server")).resolve() != (OPT / tag / "llama-server").resolve():
        say(f"note: `llama-server` in this shell still runs {shutil.which('llama-server')}; "
            f"put {BIN} first in PATH (new terminals already do, if ~/.bashrc adds it)")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.URLError as err:
        die(f"network error: {err}")
    except KeyboardInterrupt:
        sys.exit(130)
