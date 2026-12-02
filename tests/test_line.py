import os
import pathlib
import subprocess
import sys
import unittest

from build_control import state as build_state
from tests.base import IsolatedHome

ROOT = pathlib.Path(__file__).resolve().parent.parent

ARCH = {
    "zones": [{"id": "z", "name": "Zone"}],
    "components": [
        {"id": "api", "zone": "z", "kind": "Service", "name": "API", "status": "changed", "stations": ["ship"]},
        {"id": "db", "zone": "z", "kind": "Store", "name": "Database", "status": "existing"},
        {"id": "ui", "zone": "z", "kind": "Page", "name": "Page", "status": "new"},
    ],
    "connections": [{"from": "api", "to": "db", "label": "reads"}],
}


class LineCase(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.tool("init", "b", "--title", "Build B")
        self.tool("add", "b", "make", "--phase", "one", "--title", "Make the change: first pass")
        self.tool("add", "b", "ship", "--phase", "one", "--title", "Ship it", "--after", "make")
        self.tool("add", "b", "pick", "--phase", "two", "--title", "Pick a path", "--kind", "decide", "--after", "make")

    def tool(self, *args, check=True):
        proc = subprocess.run([sys.executable, "-m", "build_control", "state", *args], cwd=ROOT,
                              env={**os.environ, "BUILD_STATE_BY": "tester"}, capture_output=True, text=True)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def state(self):
        return build_state.read_state(build_state.build_path("b"), "b")

    def task(self, task_id):
        return build_state.find_task(self.state(), task_id)

    def mapped(self, task_id, stalled=None):
        return build_state.line_state(self.state(), self.task(task_id), stalled)


class StateMappingTest(LineCase):
    def test_not_started_and_running_with_a_live_worker_are_planned(self):
        self.assertEqual(self.mapped("make"), ("planned", "not-started"))
        self.tool("set", "b", "make", "running")
        self.assertEqual(self.mapped("make"), ("planned", "running"))

    def test_running_without_a_live_worker_is_stalled(self):
        self.tool("set", "b", "make", "running")
        stalled = {"make": {"reason": "no worker is linked", "live": None}}
        self.assertEqual(self.mapped("make", stalled), ("alert", "stalled"))
        view = build_state.line_view(self.state(), stalled)
        self.assertEqual(view["steps"]["make"]["reason"], "Stalled: no worker is linked")

    def test_failed_and_needs_you_are_alerts_with_the_recorded_reason(self):
        self.tool("set", "b", "make", "failed", "--note", "result: Tests broke on login. Rerun after fix.")
        self.tool("set", "b", "ship", "needs-you", "--note", "Pick the destination")
        view = build_state.line_view(self.state())
        self.assertEqual((view["steps"]["make"]["state"], view["steps"]["make"]["cue"]), ("alert", "failed"))
        self.assertEqual(view["steps"]["make"]["reason"], "Tests broke on login.")
        self.assertEqual(view["steps"]["ship"]["reason"], "Pick the destination")
        self.assertEqual(view["alerts"], ["make", "ship"])

    def test_done_is_built_unless_its_kind_deploys(self):
        self.tool("set", "b", "make", "done")
        self.assertEqual(self.mapped("make"), ("built", "done"))
        for kind in build_state.DEPLOY_KINDS:
            self.tool("edit", "b", "make", "--kind", kind)
            self.assertEqual(self.mapped("make"), ("deployed", "done"))
        self.tool("edit", "b", "make", "--kind", "")
        self.assertEqual(self.mapped("make"), ("built", "done"))

    def test_deploy_words_in_a_title_do_not_make_it_deployed(self):
        self.tool("add", "b", "dep", "--phase", "one", "--title", "Deploy to UAT2 and promote")
        self.tool("set", "b", "dep", "done")
        self.assertEqual(self.mapped("dep"), ("built", "done"))

    def test_skipped_is_built_with_a_skipped_cue(self):
        self.tool("set", "b", "make", "skipped")
        self.assertEqual(self.mapped("make"), ("built", "skipped"))

    def test_a_hold_counts_as_failed_or_stalled(self):
        self.tool("hold", "b", "ship", "--reason", "UAT2 is busy", "--on", "the UAT2 browser")
        self.assertEqual(self.mapped("ship"), ("alert", "held"))
        view = build_state.line_view(self.state())
        self.assertEqual(view["steps"]["ship"]["reason"], "Held until the UAT2 browser is free: UAT2 is busy")
        self.tool("release", "b", "ship")
        self.assertEqual(self.mapped("ship"), ("planned", "not-started"))

    def test_blocked_with_a_reason_is_an_alert_and_without_one_is_planned(self):
        self.tool("set", "b", "ship", "blocked")
        self.assertEqual(self.mapped("ship"), ("planned", "blocked"))
        self.tool("set", "b", "ship", "blocked", "--note", "Vendor login expired")
        self.assertEqual(self.mapped("ship"), ("alert", "blocked"))

    def test_a_ready_decision_needs_you(self):
        self.assertEqual(self.mapped("pick"), ("planned", "not-started"))
        self.tool("set", "b", "make", "done")
        self.assertEqual(self.mapped("pick"), ("alert", "needs-you"))
        self.assertEqual(build_state.line_view(self.state())["steps"]["pick"]["reason"], "Waiting for your decision")

    def test_counts_cover_every_step_once(self):
        self.tool("set", "b", "make", "done")
        counts = build_state.line_view(self.state())["counts"]
        self.assertEqual(counts, {"alert": 1, "planned": 1, "deployed": 0, "built": 1})

    def test_chip_names_are_short_and_drop_subtitles(self):
        self.assertEqual(build_state.chip_name("Make the change: first pass"), "Make the change")
        self.assertEqual(build_state.chip_name("Run the persona harness against the unseen set"), "Run the persona harness")
        self.assertEqual(build_state.line_view(self.state())["steps"]["make"]["chip"], "Make the change")

    def test_unblocks_lists_the_steps_that_wait_on_it(self):
        self.assertEqual(build_state.line_view(self.state())["steps"]["make"]["unblocks"], ["ship", "pick"])


class PartLinkTest(LineCase):
    def setUp(self):
        super().setUp()
        build_state.set_architecture("b", ARCH)

    def test_edit_links_a_step_to_parts_from_the_step_side(self):
        proc = self.tool("edit", "b", "make", "--parts", "db,ui")
        self.assertIn("make edited: parts", proc.stdout)
        self.assertEqual(build_state.task_parts(self.state(), "make"), ["db", "ui"])
        self.tool("edit", "b", "make", "--parts", "ui")
        self.assertEqual(build_state.task_parts(self.state(), "make"), ["ui"])
        self.tool("edit", "b", "make", "--parts", "")
        self.assertEqual(build_state.task_parts(self.state(), "make"), [])

    def test_step_links_and_part_stations_are_one_list(self):
        self.tool("edit", "b", "make", "--parts", "api")
        api = next(p for p in self.state()["architecture"]["components"] if p["id"] == "api")
        self.assertEqual(api["stations"], ["ship", "make"])

    def test_add_takes_parts(self):
        self.tool("add", "b", "fix", "--phase", "one", "--title", "Fix", "--parts", "db")
        self.assertEqual(build_state.task_parts(self.state(), "fix"), ["db"])

    def test_unknown_parts_are_refused_and_nothing_changes(self):
        proc = self.tool("edit", "b", "make", "--parts", "db,ghost", check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unknown part ghost", proc.stderr)
        self.assertEqual(build_state.task_parts(self.state(), "make"), [])

    def test_parts_need_an_architecture(self):
        build_state.clear_architecture("b")
        proc = self.tool("edit", "b", "make", "--parts", "db", check=False)
        self.assertIn("has no architecture", proc.stderr)

    def test_removing_a_part_or_a_step_drops_the_link(self):
        self.tool("edit", "b", "make", "--parts", "db,ui")
        self.tool("arch-rm", "b", "db")
        self.assertEqual(build_state.task_parts(self.state(), "make"), ["ui"])
        build_state.delete_task("b", "make")
        self.assertEqual(build_state.task_parts(self.state(), "make"), [])

    def test_a_part_takes_its_most_urgent_step_state(self):
        self.tool("edit", "b", "make", "--parts", "api")
        self.tool("set", "b", "ship", "done")
        self.assertEqual(build_state.line_view(self.state())["parts"]["api"], {"state": "planned", "steps": ["make", "ship"]})
        self.tool("set", "b", "make", "failed", "--note", "broke")
        self.assertEqual(build_state.line_view(self.state())["parts"]["api"]["state"], "alert")
        self.assertIsNone(build_state.line_view(self.state())["parts"]["db"]["state"])

    def test_stuck_steps_with_no_parts_are_listed_as_unlinked(self):
        self.tool("set", "b", "make", "failed", "--note", "broke")
        self.tool("set", "b", "ship", "failed", "--note", "broke")
        self.assertEqual(build_state.line_view(self.state())["unlinked"], ["make"])
        self.tool("edit", "b", "make", "--parts", "ui")
        self.assertEqual(build_state.line_view(self.state())["unlinked"], [])

    def test_a_status_change_is_never_blocked_by_missing_parts(self):
        self.tool("set", "b", "make", "failed", "--note", "no parts named")
        self.assertEqual(self.task("make")["status"], "failed")


if __name__ == "__main__":
    unittest.main()
