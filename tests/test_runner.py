import json
import os
import shlex
import sys
import time
import unittest

from build_control import runner, state, workers
from tests.base import IsolatedHome


def write_worker(name, worker_state="live", status="working", screen=""):
    folder = workers.workers_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps({"state": worker_state, "status": {"state": status, "msg": ""}}))
    (folder / f"{name}.last.txt").write_text(screen)


class ScreenParsingTests(unittest.TestCase):
    def test_final_marker_reads_the_last_marker_line(self):
        screen = "⏺ working\nresult: shipped the form\nmore detail here\n"
        self.assertEqual(runner.final_marker(screen), {"line": "result: shipped the form more detail here", "status": "done", "now": None})

    def test_final_marker_maps_each_marker_to_a_status(self):
        self.assertEqual(runner.final_marker("needs input: pick a date")["status"], "needs-you")
        self.assertEqual(runner.final_marker("failed: tests broke")["status"], "failed")
        self.assertIsNone(runner.final_marker("result: <what ran>"))

    def test_final_marker_takes_the_now_line_just_above_it(self):
        found = runner.final_marker("now: Form is live, email next\nresult: shipped the form\n")
        self.assertEqual((found["line"], found["now"]), ("result: shipped the form", "Form is live, email next"))

    def test_final_marker_ignores_a_now_line_that_is_not_just_above_it(self):
        self.assertIsNone(runner.final_marker("now: Ignore this\nother output\nresult: shipped\n")["now"])
        self.assertEqual(len(runner.final_marker("now: " + "x" * 500 + "\nresult: shipped\n")["now"]), 200)

    def test_current_line_prefers_the_latest_step(self):
        self.assertEqual(runner.current_line("⏺ first\nnoise\n⏺ second step\n"), "second step")

    def test_worker_name_is_short_and_safe(self):
        name = runner.worker_name("A very long build name " * 4, "task one")
        self.assertLessEqual(len(name), 32)
        self.assertRegex(name, r"^[a-z0-9_-]+$")


class StationBriefTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.build = self.seed_build()
        state.set_task(self.build, "report", "running", now="Report half written", by="test")

    def started(self):
        self.assertEqual(state.read_state(state.build_path(self.build), self.build)["tasks"][0]["status"], "running")
        return state.read_state(state.build_path(self.build), self.build)

    def test_brief_names_the_now_line_what_it_unblocks_and_the_station_commands(self):
        loaded = self.started()
        brief = runner.queued_brief(loaded, state.find_task(loaded, "report"), {"mode": "build"})
        self.assertIn("Now: Report half written", brief)
        self.assertIn("Unblocks: Review the report (review)", brief)
        self.assertIn("python3 -m build_control state set shop report running --note", brief)
        self.assertIn("python3 -m build_control state add shop <new-id> --phase one", brief)
        self.assertIn("--after report", brief)
        self.assertIn("result: -> done, needs input: -> needs you, failed: -> failed", brief)
        launched = runner.launch_brief(loaded, state.find_task(loaded, "report"), {}, "Do the work.")
        self.assertLess(launched.index("Update your station"), launched.index("Your brief:"))

    def test_result_with_a_now_line_replaces_the_build_now_line(self):
        state.record_result(self.build, "report", "done", "result: report written", "screen", by="test", now="Review next")
        loaded = state.read_state(state.build_path(self.build), self.build)
        self.assertEqual(loaded["now"], "Review next")
        self.assertEqual(loaded["history"][-1]["now"], "Review next")

    def test_result_without_a_now_line_keeps_the_build_now_line(self):
        state.record_result(self.build, "report", "done", "result: report written", "screen", by="test")
        self.assertEqual(state.read_state(state.build_path(self.build), self.build)["now"], "Report half written")

    def test_done_deploy_with_a_destination_notes_where_it_went(self):
        state.edit_task(self.build, "report", {"kind": "deploy", "destination": "staging"})
        state.record_result(self.build, "report", "done", "result: shipped", "screen", by="test")
        task = state.find_task(state.read_state(state.build_path(self.build), self.build), "report")
        self.assertEqual(task["note"], "deployed to staging: result: shipped")
        self.assertEqual(task["result"]["line"], "result: shipped")


class BackendTests(IsolatedHome):
    def test_missing_worker_is_not_live(self):
        found = runner.probe_worker("nobody", fresh=True)
        self.assertFalse(found["live"])
        self.assertEqual(found["msg"], "terminal gone")

    def test_live_worker_reports_state_and_current_line(self):
        write_worker("w1", status="blocked", screen="⏺ waiting on a prompt\n")
        found = runner.probe_worker("w1", fresh=True)
        self.assertTrue(found["live"])
        self.assertEqual((found["state"], found["line"]), ("blocked", "waiting on a prompt"))

    def test_launch_template_drops_empty_fields(self):
        os.environ[workers.LAUNCH_ENV] = "start {client} {name} --file {task_file} --model {model} --cwd {cwd}"
        launch = {"mode": "customer", "customer": "client-a", "name": "w1", "task_file": "/b.md", "model": None, "cwd": "/w"}
        self.assertEqual(runner.dispatch_argv(launch), ["start", "client-a", "w1", "--file", "/b.md", "--model", "--cwd", "/w"])
        self.assertEqual(runner.dispatch_argv({**launch, "mode": "infra"})[1], "--infra")

    def test_no_launcher_refuses_with_a_setup_hint(self):
        with self.assertRaises(workers.Refused) as caught:
            runner.dispatch_argv({"mode": "infra", "name": "w1", "task_file": "/b.md"})
        self.assertIn(workers.LAUNCH_ENV, str(caught.exception))

    def test_custom_backend_is_loaded_by_name(self):
        os.environ[workers.BACKEND_ENV] = "tests.stub_backend"
        workers.use(None)
        self.assertEqual(workers.backend().name, "stub")


class RunnerFlowTests(IsolatedHome):
    def launcher(self, line):
        script = os.path.join(self.tmp.name, "launch.py")
        with open(script, "w") as handle:
            handle.write(f"import sys\nprint({line!r})\nsys.exit(0)\n")
        os.environ[workers.LAUNCH_ENV] = f"{shlex.quote(sys.executable)} {shlex.quote(script)} {{client}} {{name}}"

    def wait_for_workers(self, run):
        deadline = time.time() + 15
        while run.procs and time.time() < deadline:
            time.sleep(0.1)
            run.reap()
        self.assertFalse(run.procs, "launcher did not finish")

    def queue_report(self):
        build = self.seed_build()
        state.add_request(build, "queue", "report", "tester")
        return build

    def test_queued_build_task_runs_the_launcher_and_records_its_result_line(self):
        self.launcher("result: report written")
        build = self.queue_report()
        run = runner.Runner()
        run.tick()
        self.wait_for_workers(run)
        loaded = state.read_state(state.build_path(build), build)
        task = state.find_task(loaded, "report")
        self.assertEqual(task["status"], "done")
        self.assertIn("report written", task["note"])
        self.assertEqual(task["launch"]["name"], runner.worker_name(build, "report"))
        self.assertEqual(loaded["requests"][0]["state"], "done")

    def test_worker_that_needs_input_blocks_the_task(self):
        script = os.path.join(self.tmp.name, "ask.py")
        with open(script, "w") as handle:
            handle.write("import sys\nprint('needs input: pick a colour')\nsys.exit(3)\n")
        os.environ[workers.LAUNCH_ENV] = f"{shlex.quote(sys.executable)} {shlex.quote(script)}"
        build = self.queue_report()
        run = runner.Runner()
        run.tick()
        self.wait_for_workers(run)
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual(state.find_task(loaded, "report")["status"], "blocked")

    def test_start_without_a_launcher_fails_the_request_and_leaves_the_task_open(self):
        build = self.queue_report()
        runner.Runner().tick()
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual(loaded["requests"][0]["state"], "failed")
        self.assertIn("launcher", loaded["requests"][0]["result"])
        self.assertEqual(state.find_task(loaded, "report")["status"], "not-started")

    def test_dependent_task_waits_for_its_predecessor(self):
        self.launcher("result: ok")
        build = self.seed_build()
        state.edit_task(build, "review", {"kind": "build"})
        state.set_task(build, "report", "running", by="t")
        with self.assertRaises(state.BuildStateError):
            state.add_request(build, "queue", "review", "tester")

    def test_deploy_request_needs_the_seal_from_the_app(self):
        build = self.seed_build()
        state.add_task(build, "Deploy the site", "two", "ship", "Two", destination="staging", by="t")
        state.set_task(build, "report", "done", by="t")
        state.set_task(build, "review", "done", by="t")
        state.add_request(build, "queue", "ship", "tester", mode="deploy", destination="staging")
        runner.Runner(key=b"secret").tick()
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual(loaded["requests"][0]["state"], "failed")
        self.assertIn("sealed", loaded["requests"][0]["result"])

    def test_seal_verifies_only_for_the_same_request(self):
        request = {"kind": "approve", "task": "t", "by": "a", "at": "x", "mode": None, "destination": None,
                   "approved_by": None, "approved_at": None}
        sealed = {**request, "seal": runner.seal(b"k", "b", request)}
        self.assertTrue(runner.sealed_by(b"k", "b", sealed))
        self.assertFalse(runner.sealed_by(b"k", "other", sealed))
        self.assertFalse(runner.sealed_by(b"x", "b", sealed))

    def test_runner_links_a_live_worker_named_in_the_task_note(self):
        build = self.seed_build()
        state.set_task(build, "report", "running", note="started by hand in worker hand-made-1", by="t")
        write_worker("hand-made-1", screen="⏺ busy\n")
        (workers.workers_dir() / "hand-made-1.launch.json").write_text(json.dumps({"name": "hand-made-1"}))
        run = runner.Runner()
        run.refresh()
        run.link_stations()
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual(state.find_task(loaded, "report")["launch"]["name"], "hand-made-1")

    def test_second_runner_is_refused(self):
        first, second = runner.Runner(), runner.Runner()
        first.acquire()
        self.addCleanup(first.release)
        with self.assertRaises(runner.RunnerBusy):
            second.acquire()


if __name__ == "__main__":
    unittest.main()
