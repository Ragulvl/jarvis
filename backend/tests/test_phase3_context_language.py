"""Phase 3 tests: persistent English default, truthful prompt/dynamic split, Live instruction, and permission preservation."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common")]

from google.genai import types  # noqa: E402

from jarvis_backend import live, permissions  # noqa: E402
from jarvis_backend.persona import build_system_prompt  # noqa: E402
from jarvis_backend.providers.base import split_system  # noqa: E402
from jarvis_backend.settings import SettingsStore, normalize_language  # noqa: E402
from jarvis_backend.tools import BY_NAME  # noqa: E402


class LanguageDefaultAndPersistenceTests(unittest.TestCase):
    def test_language_defaults_to_en_and_persists_valid_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.dat"
            s = SettingsStore(path)
            self.assertEqual(s.get("language"), "en")
            self.assertEqual(s.public()["language"], "en")

            # Empty or unsupported language values normalize strictly to English
            s.update_profile({"language": ""})
            self.assertEqual(s.get("language"), "en")
            s.update_profile({"language": "es"})
            self.assertEqual(s.get("language"), "en")

            # Explicit switch to Hindi persists across reload
            s.update_profile({"language": "hi"})
            s2 = SettingsStore(path)
            self.assertEqual(s2.get("language"), "hi")
            self.assertEqual(s2.public()["language"], "hi")

            # Explicit switch back to English persists across reload
            s2.update_profile({"language": "en"})
            s3 = SettingsStore(path)
            self.assertEqual(s3.get("language"), "en")

        self.assertEqual(normalize_language(None), "en")
        self.assertEqual(normalize_language("  fr  "), "en")
        self.assertEqual(normalize_language("HI"), "hi")


class PersonaPromptTruthfulnessAndDynamicSplitTests(unittest.TestCase):
    def test_english_default_truthfulness_and_stt_rules_in_static_prompt(self) -> None:
        p = build_system_prompt({}, [], [], tools_enabled=True, context={})
        static, dynamic = split_system(p)

        self.assertIn("Default response language: English", static)
        self.assertNotIn("chose Hindi", static)
        self.assertIn("verified: false", static)
        self.assertIn("still_open", static)
        self.assertIn("ambiguous", static)
        self.assertIn("revert that", static)
        self.assertIn("reorder", static)
        self.assertEqual(dynamic.strip().startswith("Situation"), True)

    def test_hindi_setting_switches_prompt_without_english_default_clause(self) -> None:
        p = build_system_prompt({"language": "hi"}, [], [], tools_enabled=True, context={})
        static, _ = split_system(p)
        self.assertIn("chose Hindi", static)
        self.assertNotIn("Default response language: English", static)

    def test_recent_actions_stay_after_dynamic_mark_for_prompt_caching(self) -> None:
        actions = [
            "brightness: 30%->0% (target 0%), status=ok, verified=True",
            "window_control(focus): hwnd=2002, title='Docs - Brave', verified=True, previous_hwnd=1001",
        ]
        p = build_system_prompt({"language": "en"}, [], [], tools_enabled=True, context={"recent_actions": actions})
        static, dynamic = split_system(p)
        self.assertNotIn("brightness: 30%->0%", static)
        self.assertIn("Recent desktop state & reversible actions", dynamic)
        self.assertIn("brightness: 30%->0%", dynamic)
        self.assertIn("previous_hwnd=1001", dynamic)


class LiveSystemInstructionTests(unittest.TestCase):
    def test_live_instruction_enforces_persisted_language_default(self) -> None:
        async def _noop(*_a, **_k):
            return {}

        v_default = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=_noop,
            call_agent=_noop,
            emit=lambda _e: None,
            system_prompt=lambda: "You are JARVIS.",
            tools=[],
            run_tool=_noop,
            save_turn=lambda c, u, r, label=None: "conv",
        )
        instr = v_default.build_system_instruction()
        self.assertIn("You are JARVIS.", instr)
        self.assertIn("Default response language: English", instr)

        cfg = v_default._config(types, voice=True)
        self.assertEqual(cfg.system_instruction, instr)

        v_hi = live.LiveVoice(
            api_key=lambda: "k",
            push_agent=_noop,
            call_agent=_noop,
            emit=lambda _e: None,
            system_prompt=lambda: "You are JARVIS.",
            tools=[],
            run_tool=_noop,
            save_turn=lambda c, u, r, label=None: "conv",
            language=lambda: "hi",
        )
        self.assertIn("Hindi", v_hi.build_system_instruction())
        self.assertNotIn("Default response language: English", v_hi.build_system_instruction())

        # Already-formatted prompt from build_system_prompt does not duplicate language rule
        full_sys = build_system_prompt({"language": "en"}, [], [], tools_enabled=True)
        once = live.format_live_instruction(full_sys, "en")
        self.assertEqual(once.count("Default response language: English"), 1)


class RevertPermissionsPreservedTests(unittest.TestCase):
    def test_revert_actions_still_follow_permissions_decide(self) -> None:
        self.assertEqual(
            permissions.decide(BY_NAME["close_app"], {"hwnd": 3003, "only_jarvis_opened": True}, {}, autonomy="supervised"),
            ("ask", "end_processes"),
        )
        self.assertEqual(
            permissions.decide(BY_NAME["window_control"], {"action": "close", "hwnd": 3003}, {}, autonomy="supervised"),
            ("ask", "close_windows"),
        )
        self.assertEqual(
            permissions.decide(BY_NAME["brightness"], {"level": 30}, {}, autonomy="supervised"),
            ("allow", None),
        )


if __name__ == "__main__":
    unittest.main()
