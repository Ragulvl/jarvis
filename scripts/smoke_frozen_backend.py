"""Smoke test frozen jarvis-backend.exe and jarvis-agent.exe artifacts on an isolated port/dir."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request


def main() -> int:
    root = pathlib.Path(__file__).resolve().parents[1]
    backend = root / "src-tauri" / "binaries" / "jarvis-backend" / "jarvis-backend.exe"
    agent = root / "src-tauri" / "binaries" / "jarvis-agent" / "jarvis-agent.exe"
    meta = root / "src-tauri" / "binaries" / "jarvis-backend" / "_internal" / "jarvis_backend" / "build_meta.json"
    for path in (backend, agent, meta):
        if not path.is_file():
            raise FileNotFoundError(f"Missing packaged artifact: {path}")

    sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=str(root), text=True).strip()
    meta_obj = json.loads(meta.read_text(encoding="utf-8-sig"))
    if meta_obj.get("build_sha") != sha:
        raise AssertionError(f"build_meta.json build_sha {meta_obj.get('build_sha')!r} != HEAD {sha!r}")

    td = tempfile.mkdtemp(prefix="jarvis-frozen-smoke-")
    env = os.environ.copy()
    env.update({
        "JARVIS_DATA_DIR": td,
        "JARVIS_PORT": "8774",
        "JARVIS_TOKEN": "ci-frozen-smoke-token",
    })
    proc = subprocess.Popen(
        [str(backend)],
        env=env,
        cwd=str(backend.parent),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        health = None
        for _ in range(80):
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise RuntimeError(f"Frozen backend exited ({proc.returncode}): {out!r} {err!r}")
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:8774/api/health",
                    headers={"Authorization": "Bearer ci-frozen-smoke-token"},
                )
                with urllib.request.urlopen(req, timeout=2) as r:
                    health = json.loads(r.read().decode("utf-8"))
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        if health is None:
            raise RuntimeError("Frozen backend /api/health did not respond within timeout")
        if health.get("build_sha") != sha or health.get("frozen") is not True:
            raise AssertionError(f"Unexpected frozen health payload: {health!r} (expected sha={sha!r})")

        ereq = urllib.request.Request(
            "http://127.0.0.1:8774/api/email/test",
            data=b"{}",
            method="POST",
            headers={"Authorization": "Bearer ci-frozen-smoke-token", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(ereq, timeout=3) as r:
            email_res = json.loads(r.read().decode("utf-8"))
        if "ok" not in email_res:
            raise AssertionError(f"Unexpected /api/email/test payload: {email_res!r}")

        print("Frozen smoke passed:", json.dumps({"health": health, "email_test": email_res}))
        sreq = urllib.request.Request(
            "http://127.0.0.1:8774/shutdown",
            data=b"",
            method="POST",
            headers={"Authorization": "Bearer ci-frozen-smoke-token"},
        )
        urllib.request.urlopen(sreq, timeout=2).read()
        proc.wait(timeout=8)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(td, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
