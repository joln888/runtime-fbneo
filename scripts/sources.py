#!/usr/bin/env python3
"""Collects SHA-256 verified Debian, upstream core, and RGUI font sources and packaging files into *-source.tar.

Usage: sources.py SOURCES_LOCK UPSTREAM_JSON RGUI_FONTS_LOCK VERSION OUTPUT_TAR
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time
from typing import Optional
from urllib.request import Request, urlopen

SNAPSHOT_URL = "https://snapshot.debian.org/archive/debian/{snapshot}/{path}"
EXCLUDE_TOP = {".git", ".cache", "dist", "target", "build", "__pycache__"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def find_bazel_cached_file(project: Path, filename: str, checksum: str) -> Optional[Path]:
    bazel = os.environ.get("BAZEL", "bazel")
    try:
        out = subprocess.run(
            [bazel, "info", "output_base"],
            cwd=str(project),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except Exception:
        return None
    ext_dir = Path(out) / "external"
    if not ext_dir.is_dir():
        return None
    for cand in ext_dir.rglob(filename):
        if cand.is_file() and sha256_file(cand) == checksum:
            return cand
    return None


def find_bazel_checkout(output_base: Path, repo_name: str) -> Path:
    """Locate the on-disk checkout of an external Bazel repository.

    Bazel >= 7 stores repository-rule repos under their canonical name,
    ``+<rule>+<apparent>`` (e.g. ``+git_repository+fbneo_src``), while plain
    apparent names are used by older versions and by some rule kinds. Accept
    both, plus the ``<rule>+<apparent>`` form used by extension-generated repos.
    """
    external = output_base / "external"
    candidates = [external / repo_name]
    if external.is_dir():
        candidates += sorted(p for p in external.iterdir() if p.name.endswith("+" + repo_name))
    for cand in candidates:
        if cand.is_dir():
            return cand
    raise RuntimeError(
        f"Bazel checkout not found for @{repo_name}: looked for {external / repo_name} "
        f"and any directory ending in +{repo_name}"
    )


def archive_git_source(project: Path, repo_name: str, commit: str, dest: Path, tar_prefix: str = None) -> Path:
    """Produce the corresponding-source tarball from Bazel's git checkout.

    The upstream entry carries ``"source": "git"``; the pinned commit is the
    integrity guarantee, so no sha256 round-trip through the network is needed.
    ``tar_prefix`` defaults to the upstream project name taken from the repo URL
    so the archive unpacks to e.g. ``FBNeo-94455a6/`` like the build tarball.
    """
    bazel = os.environ.get("BAZEL", "bazel")
    out = subprocess.run(
        [bazel, "info", "output_base"],
        cwd=str(project),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    checkout = find_bazel_checkout(Path(out), repo_name)
    head = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not head.startswith(commit):
        raise RuntimeError(f"@{repo_name} checkout is {head}, expected {commit}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    if not tar_prefix:
        tar_prefix = repo_name
    subprocess.run(
        ["git", "-C", str(checkout), "archive", "--format=tar.gz", f"--prefix={tar_prefix}-{commit[:7]}/", "-o", str(dest), "HEAD"],
        check=True,
    )
    return dest


def fetch_verified(url: str, checksum: str, dest: Path, project: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and sha256_file(dest) == checksum:
        return dest
    cached = find_bazel_cached_file(project, dest.name, checksum)
    if cached is not None:
        shutil.copy2(cached, dest)
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_err = None
    for attempt in range(4):
        try:
            req = Request(url, headers={"User-Agent": "gizlet-runtime-fbneo-sources/1.0"})
            with urlopen(req, timeout=240) as response, tmp.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            if sha256_file(tmp) != checksum:
                tmp.unlink(missing_ok=True)
                raise ValueError(f"Checksum mismatch for {dest.name}")
            tmp.replace(dest)
            return dest
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            last_err = exc
            if attempt < 3:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Failed fetching {url}: {last_err}")


def should_include_packaging(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return False
    if parts[0] in EXCLUDE_TOP or parts[0].startswith("bazel-"):
        return False
    if any(p == "__pycache__" for p in parts):
        return False
    if rel.suffix in (".gzl", ".sqfs"):
        return False
    return True


def main() -> None:
    if len(sys.argv) != 6:
        sys.exit(f"usage: {sys.argv[0]} SOURCES_LOCK UPSTREAM_JSON RGUI_FONTS_LOCK VERSION OUTPUT_TAR")

    lock_path = Path(sys.argv[1])
    upstream_path = Path(sys.argv[2])
    rgui_fonts_path = Path(sys.argv[3])
    version = sys.argv[4]
    output_tar = Path(sys.argv[5])
    project = Path(__file__).resolve().parent.parent
    cache_dir = project / ".cache" / "sources"

    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    upstream = json.loads(upstream_path.read_text(encoding="utf-8"))["upstream"]
    rgui_fonts = json.loads(rgui_fonts_path.read_text(encoding="utf-8"))
    snapshot = lock["snapshot"]

    debian_tasks = []
    upstream_tasks = []
    asset_tasks = []
    sources_list_lines = []

    for src in lock["sources"]:
        sources_list_lines.append(f"debian:{src['name']}={src['version']}\n")
        for f in src["files"]:
            url = SNAPSHOT_URL.format(snapshot=snapshot, path=f["path"])
            debian_tasks.append((url, f["sha256"], cache_dir / f["filename"]))

    for u in upstream:
        sources_list_lines.append(f"upstream:{u['name']}={u['commit']}\n")
        dest = cache_dir / "upstream" / u["filename"]
        if u.get("source") == "git":
            # Unpack prefix mirrors the upstream archive convention, e.g. FBNeo-94455a6/
            project_name = u["repo"].rstrip("/").rsplit("/", 1)[-1]
            archive_git_source(project, u.get("bazel_repo", u["name"]), u["commit"], dest, tar_prefix=project_name)
        else:
            upstream_tasks.append((u["url"], u["sha256"], dest))

    asset_prefix = f"assets/{rgui_fonts['name']}-{rgui_fonts['version']}"
    sources_list_lines.append(f"assets:{rgui_fonts['name']}={rgui_fonts['version']} ({rgui_fonts['commit']})\n")
    for item in rgui_fonts["files"]:
        asset_tasks.append((
            rgui_fonts["base_url"] + item["path"],
            item["sha256"],
            cache_dir / "rgui-fonts" / item["filename"],
            f"{asset_prefix}/{item['path']}",
        ))

    with ThreadPoolExecutor(max_workers=4) as pool:
        deb_futs = [pool.submit(fetch_verified, url, sha, dest, project) for url, sha, dest in debian_tasks]
        up_futs = [pool.submit(fetch_verified, url, sha, dest, project) for url, sha, dest in upstream_tasks]
        asset_futs = [
            (arcname, pool.submit(fetch_verified, url, sha, dest, project))
            for url, sha, dest, arcname in asset_tasks
        ]
        downloaded_debian = sorted(f.result() for f in deb_futs)
        downloaded_upstream = sorted(f.result() for f in up_futs)
        downloaded_assets = sorted((arcname, f.result()) for arcname, f in asset_futs)

    sources_list_path = cache_dir / "sources.list"
    sources_list_path.write_text("".join(sorted(sources_list_lines)), encoding="utf-8")

    output_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output_tar, "w", format=tarfile.PAX_FORMAT) as archive:
        archive.add(sources_list_path, arcname="sources.list")
        for path in downloaded_debian:
            archive.add(path, arcname=f"sources/{path.name}")
        for path in downloaded_upstream:
            archive.add(path, arcname=f"upstream/{path.name}")
        for arcname, path in downloaded_assets:
            archive.add(path, arcname=arcname)
        for path in sorted(project.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(project)
            if should_include_packaging(rel):
                archive.add(path, arcname=f"packaging/{rel.as_posix()}")

    print(f"Wrote corresponding source ({version}) -> {output_tar} ({output_tar.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
