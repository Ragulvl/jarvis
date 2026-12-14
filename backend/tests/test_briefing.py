import unittest
from datetime import datetime

from jarvis_backend import briefing

STATUS = {
    "cpu_percent": 23.4, "cpu_cores": 8, "process_count": 341,
    "memory": {"used_percent": 71.0, "used_gb": 11.2, "total_gb": 15.8},
    "disks": [{"drive": "C:\\", "used_percent": 82.0, "free_gb": 85.1}],
    "battery": {"percent": 64, "charging": False, "minutes_left": 190},
    "network_kb_per_s": {"down": 12.0, "up": 3.1},
    "uptime_hours": 5.2,
    "open_apps": [{"name": "WhatsApp.Root", "windows": 1, "memory_mb": 417}, {"name": "brave", "windows": 2, "memory_mb": 410}],
    "top_cpu": [{"name": "brave.exe", "cpu_percent": 6.2}, {"name": "idle.exe", "cpu_percent": 0.2}],
    "top_memory": [{"name": "MsMpEng.exe", "memory_mb": 600}],
    "flags": [],
}
NOW = datetime(2026, 10, 25, 9, 30)


class Facts(unittest.TestCase):
    def test_covers_system_and_processes(self):
        text = briefing.facts(STATUS, [{"text": "Call mum", "due": "Sun 25 Oct 18:00"}], [], None, "today at 08:10", NOW)
        for want in ("CPU 23%", "memory 71%", "Drive C:\\ 82% full", "Battery 64%, on battery, about 190 minutes left",
                     "341 processes", "WhatsApp (417 MB)", "brave (410 MB)", "brave.exe 6.2%", "MsMpEng.exe 600 MB",
                     "Call mum", "last used today at 08:10"):
            self.assertIn(want, text)
        self.assertNotIn("idle.exe", text)  # under 1% is not worth mentioning

    def test_agent_offline(self):
        text = briefing.facts(None, [], [], None, None, NOW)
        self.assertIn("agent is not connected", text)
        self.assertNotIn("No pending reminders", text)

    def test_quota_out(self):
        quota = {"models": [{"model": "gemini-3.8-flash", "used": 40, "state": "out"}, {"model": "lite", "used": 2, "state": "ready"}]}
        self.assertIn("AI requests made today: 42. Out of quota: gemini-3.8-flash.", briefing.facts(STATUS, [], [], quota, None, NOW))


class Spoken(unittest.TestCase):
    def test_greeting_and_apps(self):
        text = briefing.spoken(STATUS, [], "sir", NOW)
        self.assertTrue(text.startswith("Good morning, sir. It's 09:30."))
        self.assertIn("WhatsApp, brave open", text)
        self.assertIn("MsMpEng.exe is using the most memory", text)
        self.assertTrue(text.endswith("What do you need?"))

    def test_part_of_day(self):
        self.assertEqual(briefing.part_of_day(datetime(2026, 1, 1, 23)), "night")
        self.assertEqual(briefing.part_of_day(datetime(2026, 1, 1, 18)), "evening")

    def test_opening_prompt_speaks_first(self):
        p = briefing.opening_prompt("REPORT", "sir", NOW)
        self.assertIn("greet sir for the morning", p)
        self.assertTrue(p.endswith("REPORT"))

    def test_excludes_background_edge_and_webview2_unless_window_open(self):
        bg_status = {
            **STATUS,
            "open_apps": [{"name": "chrome", "windows": 1, "memory_mb": 500}, {"name": "msedge", "windows": 0, "memory_mb": 90}],
            "top_cpu": [
                {"name": "msedge.exe", "cpu_percent": 11.4},
                {"name": "msedgewebview2.exe", "cpu_percent": 7.8},
                {"name": "JARVIS UI (WebView2)", "cpu_percent": 6.1},
                {"name": "chrome.exe", "cpu_percent": 4.5},
            ],
            "top_memory": [
                {"name": "msedgewebview2.exe", "memory_mb": 850},
                {"name": "JARVIS UI (WebView2)", "memory_mb": 720},
                {"name": "msedge.exe", "memory_mb": 420},
                {"name": "chrome.exe", "memory_mb": 310},
            ],
        }
        report = briefing.facts(bg_status, [], [], None, None, NOW)
        prompt = briefing.opening_prompt(report, "sir", NOW)
        body = prompt.split("\n\n", 1)[1]
        self.assertNotIn("msedge", body.lower())
        self.assertNotIn("webview2", body.lower())
        self.assertNotIn("jarvis ui", body.lower())
        self.assertIn("chrome.exe 4.5%", body)

        spoken_text = briefing.spoken(bg_status, [], "sir", NOW)
        self.assertNotIn("msedge", spoken_text.lower())
        self.assertIn("chrome.exe is using the most memory", spoken_text)

        # When a real Edge browser window IS open (windows > 0), Edge remains included
        open_edge_status = {
            **bg_status,
            "open_apps": [{"name": "msedge", "windows": 1, "memory_mb": 320}],
        }
        prompt_with_edge = briefing.opening_prompt(briefing.facts(open_edge_status, [], [], None, None, NOW), "sir", NOW)
        self.assertIn("msedge.exe 11.4%", prompt_with_edge)

    def test_opening_prompt_enforces_consistent_time_of_day(self):
        late_night = datetime(2026, 12, 13, 3, 7)
        p_night = briefing.opening_prompt("REPORT", "sir", late_night)
        self.assertIn("greet sir for the night", p_night)
        self.assertIn("consistent time-of-day greeting", p_night)
        self.assertIn("never mix phrases like 'Good evening' and 'this morning'", p_night)


if __name__ == "__main__":
    unittest.main()
