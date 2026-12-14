"""Validation tests for Phase 11 CI/CD workflows, Tauri updater config, and capabilities."""
from __future__ import annotations

import json
import pathlib
import unittest
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[2]


class ReleaseConfigTests(unittest.TestCase):
    def test_github_workflows_parse_and_define_required_jobs(self) -> None:
        ci_path = ROOT / ".github" / "workflows" / "ci.yml"
        rel_path = ROOT / ".github" / "workflows" / "release.yml"
        self.assertTrue(ci_path.is_file(), f"Missing {ci_path}")
        self.assertTrue(rel_path.is_file(), f"Missing {rel_path}")

        ci = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
        self.assertIsInstance(ci, dict)
        self.assertIn("verify", ci.get("jobs", {}))
        ci_steps = "\n".join(json.dumps(s) for s in ci["jobs"]["verify"]["steps"]).replace("\\\\", "\\")
        for expected in ("backend\\tests", "agent\\tests", "src-tauri\\Cargo.toml", "npm run build"):
            self.assertIn(expected, ci_steps)

        rel = yaml.safe_load(rel_path.read_text(encoding="utf-8"))
        self.assertIsInstance(rel, dict)
        self.assertEqual(rel.get("permissions", {}).get("contents"), "write")
        rel_steps = "\n".join(json.dumps(s) for s in rel["jobs"]["release-windows"]["steps"]).replace("\\\\", "\\")
        for expected in ("-SidecarsOnly", "smoke_frozen_backend.py", "tauri-apps/tauri-action@v0", "TAURI_SIGNING_PRIVATE_KEY"):
            self.assertIn(expected, rel_steps)

    def test_tauri_configs_and_capabilities_are_valid(self) -> None:
        conf = json.loads((ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
        updater = conf["plugins"]["updater"]
        self.assertTrue(str(updater["pubkey"]).startswith("dW50cnVzdGVkIGNvbW1lbnQ6"))
        self.assertIn(
            "https://github.com/Ragulvl/jarvis/releases/latest/download/latest.json",
            updater["endpoints"],
        )
        self.assertEqual(updater["windows"]["installMode"], "passive")

        rel = json.loads((ROOT / "src-tauri" / "tauri.release.conf.json").read_text(encoding="utf-8"))
        self.assertTrue(rel["bundle"]["createUpdaterArtifacts"])
        self.assertEqual(rel["bundle"]["resources"]["binaries/jarvis-backend"], "jarvis-backend")
        self.assertEqual(rel["bundle"]["resources"]["binaries/jarvis-agent"], "jarvis-agent")

        cap = json.loads((ROOT / "src-tauri" / "capabilities" / "default.json").read_text(encoding="utf-8"))
        perms = set(cap.get("permissions", []))
        self.assertTrue({"core:default", "updater:default", "process:default"}.issubset(perms))


if __name__ == "__main__":
    unittest.main(verbosity=2)
