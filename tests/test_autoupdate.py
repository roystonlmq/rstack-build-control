import datetime
import os
import shlex
import sys
import time
import unittest

from build_control import runner, state, workers
from tests.base import IsolatedHome
from tests.test_runner import write_worker

LAUNCH = {"mode": "customer", "customer": "client-a", "name": "w1", "task_file": "/b.md", "billing": "api"}
NOW = datetime.datetime.fromisoformat("2026-12-03T21:45:00+08:00")


class MarkerReadingTests(unittest.TestCase):
    def test_terminal_junk_is_stripped_from_the_line(self):
        found = runner.final_marker("result: shipped │ the form ░▒ ⠋ done\n")
        self.assertEqual(found["line"], "result: shipped the form done")

    def test_status_token_overrides_the_prefix(self):
        self.assertEqual(runner.final_marker("result: Run 8 status=failed")["status"], "failed")
        self.assertEqual(runner.final_marker("failed: retry worked status=pass")["status"], "done")
        self.assertEqual(runner.final_marker("result: waiting on review status=needs-you")["status"], "needs-you")

    def test_result_that_says_the_bar_was_missed_or_the_run_blocked_is_failed(self):
        for line in ("result: Run 7 pass bar was missed", "result: did not meet the pass bar", "result: Run 3 blocked"):
            self.assertEqual(runner.final_marker(line)["status"], "failed", line)
        self.assertEqual(runner.final_marker("result: bar met, nothing blocked")["status"], "done")

    def test_scores_become_a_run_with_its_label(self):
        found = runner.final_marker("result: Run 8 practice=26/26 unseen=7/7 serious=0, bar met")
        run = runner.run_of(found)
        self.assertEqual((run["label"], run["status"]), ("Run 8", "pass"))
        self.assertEqual(run["scores"], {"practice": "26/26", "unseen": "7/7", "serious": "0"})
        self.assertIsNone(runner.run_of(runner.final_marker("result: shipped the form")))

    def test_now_summary_names_the_station_status_worker_and_line(self):
        task = {"title": "Run the pass bar"}
        found = runner.final_marker("result: Run 7 pass bar was missed")
        self.assertEqual(runner.now_summary(task, found, "w1", NOW),
                         "03/12 21:45: Run the pass bar failed (w1). Run 7 pass bar was missed")
        said = runner.final_marker("now: Review next\nresult: done")
        self.assertEqual(runner.now_summary(task, said, "w1", NOW), "03/12 21:45: Review next")


class AutoUpdateTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.build = self.seed_build()
        state.save_launch(self.build, "report", LAUNCH, by="test")
        state.set_task(self.build, "report", "running", note="started", by="test")

    def loaded(self):
        return state.read_state(state.build_path(self.build), self.build)

    def settle(self):
        pass_ = runner.Runner()
        pass_.refresh()
        pass_.record_finished()

    def test_finished_worker_sets_station_now_line_and_run(self):
        write_worker("w1", worker_state="gone", screen="result: Run 8 practice=26/26 unseen=7/7, bar met\n")
        self.settle()
        loaded = self.loaded()
        task = state.find_task(loaded, "report")
        self.assertEqual(task["status"], "done")
        self.assertRegex(loaded["now"], r"^\d\d/\d\d \d\d:\d\d: Write the report done \(w1\)\. Run 8 practice=26/26")
        self.assertEqual([(r["label"], r["status"]) for r in task["runs"]], [("Run 8", "pass")])
        self.assertEqual(loaded["history"][-1]["run"], "Run 8")

    def test_missed_bar_marks_the_station_failed_and_records_a_failed_run(self):
        write_worker("w1", worker_state="gone", screen="result: Run 9 practice=24/26, pass bar missed\n")
        self.settle()
        task = state.find_task(self.loaded(), "report")
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["runs"][0]["status"], "fail")


class LaunchFlowTests(IsolatedHome):
    def launcher(self, body):
        script = os.path.join(self.tmp.name, "launch.py")
        with open(script, "w") as handle:
            handle.write(body)
        os.environ[workers.LAUNCH_ENV] = f"{shlex.quote(sys.executable)} {shlex.quote(script)} {{client}} {{name}}"

    def run_queued(self):
        build = self.seed_build()
        state.add_request(build, "queue", "report", "tester")
        run = runner.Runner()
        run.tick()
        started = state.read_state(state.build_path(build), build)["now"]
        deadline = time.time() + 15
        while run.procs and time.time() < deadline:
            time.sleep(0.1)
            run.reap()
        return started, state.read_state(state.build_path(build), build)

    def test_starting_a_worker_sets_the_now_line(self):
        self.launcher("import time\ntime.sleep(1)\nprint('result: written')\n")
        started, _ = self.run_queued()
        self.assertRegex(started, r"^\d\d/\d\d \d\d:\d\d: shop-report\S* started on Write the report$")

    def test_a_worker_that_exits_with_no_marker_fails_the_station_and_sets_the_now_line(self):
        self.launcher("import sys\nsys.exit(1)\n")
        _, loaded = self.run_queued()
        self.assertEqual(state.find_task(loaded, "report")["status"], "failed")
        self.assertRegex(loaded["now"], r"Write the report failed \(\S+\)\. exit 1$")


if __name__ == "__main__":
    unittest.main()
