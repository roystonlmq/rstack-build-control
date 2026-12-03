import json
import os
import pathlib
import subprocess
import sys

from build_control import state as build_state
from tests.base import IsolatedHome

ROOT = pathlib.Path(__file__).resolve().parent.parent


class RunRecordTest(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.build = self.seed_build()

    def loaded(self):
        return build_state.read_state(build_state.build_path(self.build), self.build)

    def tool(self, *args):
        return subprocess.run([sys.executable, "-m", "build_control", "state", *args], cwd=ROOT,
                              env={**os.environ, "BUILD_STATE_BY": "tester"}, capture_output=True, text=True)

    def test_run_records_scores_and_numbers_itself(self):
        build_state.add_run(self.build, "report", "fail", "practice 24/26", scores={"practice": "24/26"}, by="t")
        build_state.add_run(self.build, "report", "pass", "practice 26/26", scores={"practice": "26/26"}, by="t")
        labels = [run["label"] for run in build_state.find_task(self.loaded(), "report")["runs"]]
        self.assertEqual(labels, ["Run 1", "Run 2"])

    def test_same_label_replaces_the_record(self):
        build_state.add_run(self.build, "report", "fail", "first", label="Run 7", by="t")
        message = build_state.add_run(self.build, "report", "pass", "second", label="Run 7", by="t")
        self.assertIn("replaced Run 7", message)
        self.assertEqual([r["result"] for r in build_state.find_task(self.loaded(), "report")["runs"]], ["second"])

    def test_runs_view_lists_every_run_newest_first(self):
        build_state.add_run(self.build, "report", "fail", "old", label="Run 1", at="2026-12-01T10:00:00+08:00", by="t")
        build_state.add_run(self.build, "review", "pass", "new", label="Run 2", at="2026-12-02T10:00:00+08:00", by="t")
        runs = build_state.line_view(self.loaded())["runs"]
        self.assertEqual([(r["label"], r["task"]) for r in runs], [("Run 2", "review"), ("Run 1", "report")])

    def test_bad_scores_status_and_time_are_refused(self):
        for call in (lambda: build_state.add_run(self.build, "report", "pass", "x", scores={"Bad Key": "1"}),
                     lambda: build_state.add_run(self.build, "report", "maybe", "x"),
                     lambda: build_state.add_run(self.build, "report", "pass", "x", at="yesterday"),
                     lambda: build_state.parse_scores(["noequals"])):
            with self.assertRaises(build_state.BuildStateError):
                call()

    def test_run_command_and_show(self):
        proc = self.tool("run", self.build, "report", "--status", "pass", "--result", "bar met", "--label", "Run 8",
                         "--scores", "practice=26/26", "unseen=7/7")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        shown = self.tool("show", self.build).stdout
        self.assertIn("run: Run 8 [pass]", shown)
        self.assertIn("practice=26/26 unseen=7/7: bar met", shown)

    def test_record_result_with_a_run_adds_it_in_the_same_write(self):
        build_state.set_task(self.build, "report", "running", by="t")
        run = {"label": None, "status": "fail", "result": "bar missed", "scores": {"practice": "24/26"}}
        message = build_state.record_result(self.build, "report", "failed", "failed: bar missed", "screen", by="t", run=run)
        self.assertIn("Run 1 recorded", message)
        self.assertEqual(self.loaded()["history"][-1]["run"], "Run 1")
