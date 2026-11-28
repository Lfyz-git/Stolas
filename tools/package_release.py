"""Prepare a release archive with verified APKs; never publish or change a tag."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import deploy, lock_apk, resources


def package(source, output, version):
    if not re.fullmatch(r"v\d+\.\d+\.\d+", version):
        raise ValueError("Expected a version such as v0.6.7")
    if resources.core_version(source) != version[1:]:
        raise ValueError("Version must match compose.yaml; prepare version metadata first")
    if output.exists():
        raise ValueError("Output directory already exists; release artifacts are never overwritten")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="stolas-package-", dir=output.parent) as temporary:
        staging = Path(temporary)
        tree = staging / ("Stolas-" + version)
        tree.mkdir()
        # Only the public runtime and installer, never .env, local config, state,
        # Git metadata or host files. Keep the normal archive/install.sh contract.
        files = set(deploy.runtime_files(source).values())
        files.update(source / name for name in (
            "bootstrap.sh", "install.sh", "README.md", "tools/lock_apk.py"))
        files.update((source / "docs").glob("*.md"))
        files.update((source / "docs").glob("*.svg"))
        for path in sorted(files):
            relative = path.relative_to(source)
            destination = tree / relative
            if path.is_symlink():
                raise ValueError("Release source must contain regular files")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
        lock_apk.bundle(tree)
        lock_apk.check_lock(tree)
        filename = "stolas-" + version + ".tar.gz"
        archive = staging / filename
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(tree, arcname=tree.name)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        # All downloads and validation succeeded before exposing any artifact.
        output.mkdir()
        archive.replace(output / filename)
        (output / "SHA256SUMS").write_text(digest + "  " + filename + "\n")
    return output / filename


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True, help="new output directory")
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    try:
        print(package(args.source.resolve(), args.output.resolve(), args.version))
    except (ValueError, OSError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
