"""Package committed plugin files, then verify ZIP bytes and CRC."""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT.parent)
    parser.add_argument("--git", default=shutil.which("git") or "git")
    args = parser.parse_args()
    def git(*params):
        return subprocess.check_output([args.git, "-C", str(ROOT), *params])
    assert Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() == ROOT
    assert not git("status", "--porcelain"), "Commit or remove local changes first"
    names = git("ls-tree", "-r", "--name-only", "HEAD").decode().splitlines()
    files = {name: git("show", f"HEAD:{name}") for name in names}
    manifest = json.loads(files["_manifest.json"])
    prefix = "maibot_battlenet/"
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"maibot_battlenet-{manifest['version']}.zip"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            archive.writestr(prefix + name, content)
    with zipfile.ZipFile(target) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {prefix + name for name in files}
        for name, content in files.items():
            assert archive.read(prefix + name) == content
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".zip.sha256").write_text(f"{digest}  {target.name}\n", "ascii")
    print(json.dumps({"archive": str(target), "files": len(files), "sha256": digest,
                      "commit": git("rev-parse", "HEAD").decode().strip()}, indent=2))


if __name__ == "__main__":
    main()
