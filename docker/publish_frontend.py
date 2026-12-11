"""Install a trusted Vite dist directory into a Linux static site."""

import argparse
import gzip
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory


def install_file(source: Path, target: Path) -> None:
    # Replace whole files so a running web worker never reads a partial asset.
    with NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            with source.open("rb") as reader:
                shutil.copyfileobj(reader, temp)
            temp.flush()
            os.fchmod(temp.fileno(), 0o644)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def publish(dist: Path, site: Path) -> None:
    dist = dist.resolve(strict=True)
    site = site.resolve(strict=True)
    if dist == site or dist in site.parents or site in dist.parents or site == Path("/"):
        raise ValueError("Supply separate build and site directories")
    entry = Path("index.html")
    variants = [Path("index.html.gz"), Path("index.html.br")]
    if not (dist / entry).is_file():
        raise ValueError("Missing dist/index.html")
    files = []
    directories = []
    for source in sorted(dist.rglob("*")):
        relative = source.relative_to(dist)
        target = site / relative
        if source.is_symlink() or target.is_symlink() or target.resolve() != target:
            raise ValueError(f"Unexpected symbolic link: {relative}")
        if source.is_dir():
            directories.append(target)
        elif source.is_file():
            files.append(relative)
        else:
            raise ValueError(f"Unexpected build entry: {relative}")

    site.chmod(0o755)
    for directory in directories:
        directory.mkdir(exist_ok=True)
        directory.chmod(0o755)
    for relative in files:
        if relative != entry and relative not in variants:
            install_file(dist / relative, site / relative)
    # Build from the canonical HTML even when the archive contains old sidecars.
    with TemporaryDirectory() as staging:
        gz = Path(staging) / "index.html.gz"
        gz.write_bytes(gzip.compress((dist / entry).read_bytes(), mtime=0))
        # While switching, every encoding can fall back to the canonical entry.
        for variant in variants:
            (site / variant).unlink(missing_ok=True)
        install_file(dist / entry, site / entry)
        install_file(gz, site / variants[0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path)
    parser.add_argument("site", type=Path)
    args = parser.parse_args()
    publish(args.dist, args.site)
