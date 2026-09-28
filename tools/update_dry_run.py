"""End-to-end dry run of the self-update pipeline without touching the install.

1. check() against the live GitHub release
2. download zip + .sha256, verify, safe-extract, locate the app folder
3. run the real swap helper script against a sandbox folder (fake PID,
   no-op launcher) and verify mirror + backup + cleanup

    .venv\\Scripts\\python.exe tools\\update_dry_run.py
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wireless_limitless import updater  # noqa: E402


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    info, newer = updater.check()
    print(f"latest release {info.version} (newer than running: {newer})")
    with tempfile.TemporaryDirectory(prefix="wl-dry-") as tmp:
        tmp = Path(tmp)
        archive, sha_file = tmp / info.zip_name, tmp / "sha.txt"
        updater._download(info.zip_url, archive)
        updater._download(info.sha_url, sha_file)
        expected = sha_file.read_text().split()[0]
        ok = expected == sha256(archive)
        print(f"zip {archive.stat().st_size / 2**20:.1f} MB, sha256 match: {ok}")
        if not ok:
            return 1
        stage = tmp / "stage"
        updater.safe_extract(archive, stage)
        root = updater._find_app_root(stage)
        print("app root in zip:", root.relative_to(tmp))

        # Sandbox swap: dst has an obsolete file; src is a tiny fake "new build".
        dst = tmp / "sandbox" / "WirelessLimitless"
        (dst / "_internal").mkdir(parents=True)
        (dst / "obsolete.txt").write_text("old")
        (dst / "version.txt").write_text("1.0.0")
        src = tmp / "newbuild"
        (src / "_internal").mkdir(parents=True)
        (src / "version.txt").write_text("9.9.9")
        (src / "noop.vbs").write_text("")
        work = tmp / "work"
        work.mkdir()
        script = tmp / "apply.cmd"
        script.write_text(updater._APPLY_SCRIPT, encoding="ascii")
        env = dict(os.environ, WL_PID="999999", WL_SRC=str(src), WL_DST=str(dst),
                   WL_BAK=str(tmp / "backup"), WL_WORK=str(work), WL_EXE="noop.vbs")
        cmd = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
        subprocess.run([str(cmd), "/d", "/c", str(script)], env=env, timeout=60,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        time.sleep(1.0)
        checks = {
            "new file mirrored": (dst / "version.txt").read_text() == "9.9.9",
            "obsolete file removed": not (dst / "obsolete.txt").exists(),
            "backup kept old build": (tmp / "backup" / "obsolete.txt").exists(),
            "work dir cleaned": not work.exists(),
            "helper deleted itself": not script.exists(),
        }
        for name, passed in checks.items():
            print(f"  {'PASS' if passed else 'FAIL'}  {name}")
        return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
