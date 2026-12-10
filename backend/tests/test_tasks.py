"""Task mode: pausing holds the next step, handing back makes JARVIS look again, stop ends it, a task
cut short by a restart is offered once, never resumed on its own.

A plan is shown in the panel with a 10-second window to cancel: no cancel and execution starts on its
own; a cancel during the window aborts the task before any further tool runs. A request without a plan
becomes visible after three tool calls; a planned task gets 25 model rounds instead of 8."""
import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[2] / "common"),
                str(Path(__file__).resolve().parent)]

import httpx

from jarvis_backend import tasks as tasks_mod
from jarvis_backend.db import DB  # noqa: E402
from jarvis_backend.tasks import PLAN_ROUNDS, Tasks, TaskStopped  # noqa: E402
from jarvis_backend.providers.base import ToolCall

from test_stream import _StreamLLM, _make_svc, _app, _chat, _frames  # noqa: E402


class TaskMode(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.dir.name) / "t.db")
        self.tasks = Tasks(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.dir.cleanup()

    async def test_plan_makes_it_visible_and_raises_the_limit(self) -> None:
        t = self.tasks.begin("tidy my downloads", "c1", [])
        self.assertEqual(t.max_rounds, 8)  # an unplanned request is short-lived
        self.assertFalse(t.visible)
        self.tasks.set_plan(["List the folder", "Sort files", "Report"], 1)
        self.assertTrue(t.visible)
        self.assertEqual((t.current, t.max_rounds), (1, PLAN_ROUNDS))
        self.assertEqual(self.tasks.current.view()["plan"], ["List the folder", "Sort files", "Report"])

    async def test_plan_window_only_opens_for_a_new_or_changed_plan(self) -> None:
        t = self.tasks.begin("x", "c1", [])
        first = self.tasks.set_plan(["a", "b", "c"], 0)
        self.assertTrue(first["window"])  # the first plan opens the 10-second cancel window
        again = self.tasks.set_plan(["a", "b", "c"], 1)  # progress update: same steps, new current
        self.assertFalse(again["window"])  # no new wait between steps
        self.assertEqual(again["working_on"], "b")
        self.assertTrue(self.tasks.set_plan(["a", "b", "d"], 1)["window"])  # a re-plan opens it again

    async def test_becomes_visible_on_the_third_tool_call(self) -> None:
        t = self.tasks.begin("x", "c1", [])
        for i in range(2):
            t.actions.append({"label": f"step {i + 1}", "status": "done"})
        self.assertFalse(t.visible)  # two steps: still an ordinary request
        t.actions.append({"label": "step 3", "status": "done"})
        self.assertTrue(t.visible)  # the third tool call promotes it to the panel

    async def test_cancel_during_the_plan_window_aborts_before_any_tool(self) -> None:
        old = tasks_mod.PLAN_WINDOW_S
        tasks_mod.PLAN_WINDOW_S = 0.3
        try:
            t = self.tasks.begin("x", "c1", [])
            self.tasks.set_plan(["a", "b"], 0)

            async def stop_it() -> None:
                await asyncio.sleep(0.05)
                t.status = "stopped"  # the user pressed cancel

            asyncio.create_task(stop_it())
            self.assertTrue(await asyncio.wait_for(self.tasks.plan_window(t), 2))
            with self.assertRaises(TaskStopped):  # the next step (any tool) never runs
                await self.tasks.checkpoint(t)
        finally:
            tasks_mod.PLAN_WINDOW_S = old

    async def test_no_cancel_the_plan_window_passes_and_execution_continues(self) -> None:
        old = tasks_mod.PLAN_WINDOW_S
        tasks_mod.PLAN_WINDOW_S = 0.05
        try:
            t = self.tasks.begin("x", "c1", [])
            self.tasks.set_plan(["a", "b"], 0)
            self.assertFalse(await asyncio.wait_for(self.tasks.plan_window(t), 2))
            self.assertIsNone(await self.tasks.checkpoint(t))  # the next step goes ahead
        finally:
            tasks_mod.PLAN_WINDOW_S = old

    async def test_pause_holds_the_next_step_until_resumed(self) -> None:
        t = self.tasks.begin("x", "c1", [])
        self.tasks.set_plan(["a", "b"], 1)
        self.tasks.control(t.id, "pause")
        step = asyncio.create_task(self.tasks.checkpoint(t))
        await asyncio.sleep(0.05)
        self.assertFalse(step.done())
        self.tasks.control(t.id, "resume")
        self.assertIsNone(await asyncio.wait_for(step, 1))
        view = self.tasks.current.view()
        self.assertEqual(view["current"], 1)  # the state shows which step was active

    async def test_take_over_then_hand_back_says_look_again_once(self) -> None:
        t = self.tasks.begin("x", "c1", [])
        self.tasks.control(t.id, "take_over")
        step = asyncio.create_task(self.tasks.checkpoint(t))
        await asyncio.sleep(0.05)
        self.tasks.control(t.id, "hand_back")
        self.assertEqual(await asyncio.wait_for(step, 1), "handed_back")
        self.assertIsNone(await self.tasks.checkpoint(t))

    async def test_stop_ends_a_paused_task(self) -> None:
        t = self.tasks.begin("x", "c1", [])
        self.tasks.control(t.id, "pause")
        step = asyncio.create_task(self.tasks.checkpoint(t))
        await asyncio.sleep(0.05)
        self.assertTrue(self.tasks.stop_all())
        with self.assertRaises(TaskStopped):
            await asyncio.wait_for(step, 1)

    async def test_cut_short_by_a_restart_is_offered_once(self) -> None:
        acts = [{"label": "Listed Downloads", "status": "done"}]
        t = self.tasks.begin("tidy my downloads", "c1", acts)
        self.tasks.set_plan(["List", "Sort", "Report"], 1)
        await self.tasks.checkpoint(t)  # saved while running; then JARVIS closes
        again = Tasks(self.db)
        offer = again.offer()
        self.assertEqual((offer["goal"], offer["current"], offer["done_steps"]), ("tidy my downloads", 1, ["Listed Downloads"]))
        prompt = again.continue_prompt(offer["id"])
        self.assertIn("check the current state first", prompt)
        self.assertIn("Listed Downloads", prompt)
        self.assertIsNone(again.offer())


class PlanWindowOverSSE(unittest.TestCase):
    """The stream carries the plan to the panel, waits the window, and either carries on or is stopped."""

    def _run(self, coro):
        return asyncio.run(coro)

    def _stream(self, svc, llm, stop_after=None):
        app = _app(svc)

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                if stop_after is not None:
                    async def stopper():
                        # Wait for the plan to actually be shown (the window to be
                        # OPEN), then cancel. An absolute sleep from stream start
                        # raced the pipeline under load: the stopper could fire
                        # before any task existed, the window then passed, and the
                        # test flaked. Polling makes the cancel land inside the
                        # window deterministically.
                        deadline = asyncio.get_running_loop().time() + 5.0
                        while (svc.tasks.current is None or not svc.tasks.current.plan) and \
                                asyncio.get_running_loop().time() < deadline:
                            await asyncio.sleep(0.01)
                        svc.tasks.stop_all()  # the user hits cancel while the window is open
                    asyncio.create_task(stopper())
                return await _chat(c, "tidy my downloads")

        return self._run(go()), llm

    def test_task_plan_event_then_execution_proceeds_when_not_cancelled(self):
        """Validates: Requirements 13.1 — the plan is displayed, and execution begins automatically if not cancelled."""
        ran = {"after": False}

        async def agent(self, execute, kw):
            out = await execute(ToolCall(id="p1", name="set_plan", args={"steps": ["List the folder", "Sort files", "Report"], "current": 0}))
            if not out.get("ok"):
                raise AssertionError(out)
            ran["after"] = True
            await execute(ToolCall(id="t1", name="find_apis", args={"query": "weather"}))
            return "Sorted your downloads, sir."

        llm = _StreamLLM(agent=agent)
        svc, d = _make_svc(llm)
        old = tasks_mod.PLAN_WINDOW_S
        tasks_mod.PLAN_WINDOW_S = 0.15
        try:
            body, _ = self._stream(svc, llm)
        finally:
            tasks_mod.PLAN_WINDOW_S = old
            svc.db.close()
            d.cleanup()
        frames = _frames(body)
        plans = [p for e, p in frames if e == "task_plan"]
        self.assertEqual(len(plans), 1, "exactly one plan event per plan")
        self.assertEqual([s for s in plans[0]["plan"]], ["List the folder", "Sort files", "Report"])
        tools = [(p["tool"], p["status"]) for e, p in frames if e == "tool"]
        self.assertIn(("set_plan", "done"), tools)
        self.assertIn(("find_apis", "done"), tools)  # execution went ahead once the window passed
        self.assertEqual(frames[-1][0], "done")
        self.assertTrue(ran["after"])

    def test_cancel_during_the_window_stops_the_task_before_any_tool_runs(self):
        """Validates: Requirements 13.1 — a cancel in the window aborts the task before execution begins."""
        ran = {"after": False}

        async def agent(self, execute, kw):
            out = await execute(ToolCall(id="p1", name="set_plan", args={"steps": ["List the folder", "Sort files"], "current": 0}))
            if not out.get("ok"):
                raise AssertionError(out)
            ran["after"] = True
            await execute(ToolCall(id="t1", name="find_apis", args={"query": "weather"}))
            return "Never reached."

        llm = _StreamLLM(agent=agent)
        svc, d = _make_svc(llm)
        old = tasks_mod.PLAN_WINDOW_S
        tasks_mod.PLAN_WINDOW_S = 3.0
        try:
            body, _ = self._stream(svc, llm, stop_after=True)
            row = svc.db.one("SELECT content FROM messages WHERE role='model' ORDER BY created_at DESC LIMIT 1")
        finally:
            tasks_mod.PLAN_WINDOW_S = old
            svc.db.close()
            d.cleanup()
        frames = _frames(body)
        events = [e for e, _ in frames]
        self.assertIn("task_plan", events)
        tools = [p["tool"] for e, p in frames if e == "tool" and p["status"] == "done"]
        self.assertNotIn("find_apis", tools)  # no tool ran after the plan
        self.assertEqual(frames[-1][0], "done")
        deltas = "".join(p["text"] for e, p in frames if e == "delta")
        self.assertIn("Stopped", deltas)
        self.assertIn("Stopped", row["content"])

    def test_a_progress_update_does_not_wait_again(self):
        """Validates: Requirements 13.1 — the cancel window is at the plan, not at every step; execution
        auto-proceeds past progress updates of the same plan."""
        async def agent(self, execute, kw):
            out = await execute(ToolCall(id="p1", name="set_plan", args={"steps": ["List the folder", "Sort files"], "current": 0}))
            if not out.get("ok"):
                raise AssertionError(out)
            started = time.monotonic()
            out = await execute(ToolCall(id="p2", name="set_plan", args={"steps": ["List the folder", "Sort files"], "current": 1}))
            if not out.get("ok"):
                raise AssertionError(out)
            took = time.monotonic() - started
            if took > 3.0:  # the window is 3s here: an unwanted wait adds the full
                            # window, unmissable; mere scheduling noise stays far below
                raise AssertionError(f"progress update waited {took:.2f}s")
            await execute(ToolCall(id="t1", name="find_apis", args={"query": "weather"}))
            return "Sorted your downloads, sir."

        llm = _StreamLLM(agent=agent)
        svc, d = _make_svc(llm)
        old = tasks_mod.PLAN_WINDOW_S
        tasks_mod.PLAN_WINDOW_S = 3.0
        try:
            body, _ = self._stream(svc, llm)
        finally:
            tasks_mod.PLAN_WINDOW_S = old
            svc.db.close()
            d.cleanup()
        frames = _frames(body)
        plans = [e for e, _ in frames if e == "task_plan"]
        self.assertEqual(len(plans), 2, "both the plan and its progress update reach the panel")
        self.assertEqual(frames[-1][0], "done")
        tools = [p["tool"] for e, p in frames if e == "tool" and p["status"] == "done"]
        self.assertIn("find_apis", tools)


if __name__ == "__main__":
    unittest.main()
