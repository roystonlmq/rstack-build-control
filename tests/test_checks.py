import datetime
import copy
import json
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
        {"id": "api", "zone": "z", "kind": "Service", "name": "API", "status": "changed", "stations": ["make", "ship"]},
        {"id": "db", "zone": "z", "kind": "Store", "name": "Database", "status": "existing"},
        {"id": "page", "zone": "z", "kind": "Page", "name": "Page", "status": "new", "stations": ["make"]},
    ],
    "connections": [{"from": "api", "to": "db", "label": "reads", "station": "make"}],
}


class CheckCase(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.dir = build_state.state_dir()
        self.tool("init", "b", "--title", "Build B", "--now", "Starting")
        self.tool("add", "b", "make", "--phase", "one", "--title", "Make the change")
        self.tool("add", "b", "ship", "--phase", "one", "--title", "Ship it", "--after", "make", "--kind", "deploy")
        self.tool("add", "b", "tidy", "--phase", "two", "--title", "Tidy up", "--after", "make")
        self.tool("arch-set", "b", "--file", "-", stdin=json.dumps(ARCH))

    def tool(self, *args, stdin=None, check=True):
        proc = subprocess.run([sys.executable, "-m", "build_control", "state", *args], cwd=ROOT,
                              env={**os.environ, "BUILD_STATE_BY": "tester"}, capture_output=True, text=True, input=stdin)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def state(self):
        return build_state.read_state(self.dir / "b.json", "b")

    def write(self, state):
        (self.dir / "b.json").write_text(json.dumps(state))

    def findings(self, state=None, check=None):
        report = build_state.check_build(state or self.state())
        return [f for f in report["findings"] if check is None or f["check"] == check]

    def finish_all(self):
        for task in ("make", "ship", "tidy"):
            self.tool("set", "b", task, "done")


class CleanBuildTest(CheckCase):
    def test_a_consistent_build_has_no_findings_and_exits_zero(self):
        self.tool("edit", "b", "tidy", "--parts", "db")
        self.finish_all()
        self.assertEqual(self.findings(), [])
        proc = self.tool("check", "b")
        self.assertEqual(proc.stdout.strip(), "b: 0 problems, 0 warnings")


class PartMarkerTest(CheckCase):
    def test_finished_step_on_a_part_with_the_wrong_marker_is_a_problem(self):
        self.finish_all()
        state = self.state()
        line = build_state.line_view(state)
        line["parts"]["page"]["state"] = None
        found = build_state.check_part_markers(state, line)
        self.assertEqual([(f["level"], f["check"]) for f in found], [("problem", "part-marker")])
        self.assertIn("make is built and names part page, but the part shows no marker", found[0]["message"])

    def test_step_missing_from_the_architecture_view_is_a_problem(self):
        self.finish_all()
        state = self.state()
        line = build_state.line_view(state)
        line["parts"]["api"]["steps"].remove("ship")
        messages = [f["message"] for f in build_state.check_part_markers(state, line)]
        self.assertIn("ship names part api, but the architecture view does not list it on that part", messages)

    def test_marker_held_back_by_another_open_station_is_not_a_problem(self):
        self.tool("set", "b", "make", "done")
        line = build_state.line_view(self.state())
        self.assertEqual(line["parts"]["api"]["state"], "planned")
        self.assertEqual(self.findings(check="part-marker"), [])


class PartLinkTest(CheckCase):
    def test_new_or_changed_part_without_a_station_is_a_problem(self):
        state = self.state()
        state["architecture"]["components"][2]["stations"] = []
        self.write(state)
        found = self.findings(check="part-unlinked")
        self.assertEqual(len(found), 1)
        self.assertIn("part page is new but no station builds it", found[0]["message"])
        self.assertIn("python3 -m build_control state edit b <station> --parts page", found[0]["fix"])

    def test_existing_part_without_a_station_is_fine(self):
        self.assertEqual(self.findings(check="part-unlinked"), [])

    def test_stations_that_do_not_exist_are_problems(self):
        state = self.state()
        state["architecture"]["components"][0]["stations"].append("ghost")
        state["architecture"]["connections"][0]["station"] = "gone"
        self.write(state)
        messages = [f["message"] for f in self.findings(check="part-station")]
        self.assertEqual(len(messages), 2)
        self.assertIn("part api names station ghost", messages[0])
        self.assertIn("connection api -> db names station gone", messages[1])


class NotOnMapTest(CheckCase):
    def test_finished_step_with_no_part_is_a_warning(self):
        self.finish_all()
        found = self.findings(check="not-on-map")
        self.assertEqual([(f["level"], f["message"]) for f in found],
                         [("warning", "tidy is built but names no part, so it counts on Process only")])

    def test_builds_without_an_architecture_skip_it(self):
        self.tool("arch-clear", "b")
        self.finish_all()
        self.assertEqual(self.findings(check="not-on-map"), [])


class CountsTest(CheckCase):
    def test_headers_count_stations_on_process_and_parts_on_architecture(self):
        self.tool("set", "b", "make", "done")
        headers = build_state.line_view(self.state())["headers"]
        self.assertEqual(headers["process"]["counts"], {"alert": 0, "planned": 2, "deployed": 0, "built": 1})
        self.assertEqual(headers["process"]["text"], "1 of 3 stations built or deployed")
        self.assertEqual(headers["architecture"]["counts"], {"alert": 0, "planned": 1, "deployed": 0, "built": 1})
        self.assertEqual(headers["architecture"]["unmarked"], 1)
        self.assertEqual(headers["architecture"]["text"], "1 of 3 parts built or deployed")

    def test_header_that_disagrees_with_the_stations_is_a_problem(self):
        state = self.state()
        line = build_state.line_view(state)
        line["headers"]["process"] = build_state.view_header(["built"] * 3, "stations")
        line["headers"]["architecture"]["counts"]["built"] += 1
        found = build_state.check_counts(state, line)
        self.assertEqual([f["check"] for f in found], ["counts", "counts"])
        self.assertIn("process header says", found[0]["message"])
        self.assertIn("architecture header says", found[1]["message"])

    def test_architecture_header_without_an_architecture_is_a_problem(self):
        self.tool("arch-clear", "b")
        state = self.state()
        line = build_state.line_view(state)
        self.assertIsNone(line["headers"]["architecture"])
        line["headers"]["architecture"] = line["headers"]["process"]
        self.assertEqual([f["check"] for f in build_state.check_counts(state, line)], ["counts"])

    def test_stalled_steps_count_as_alerts_on_both_tabs(self):
        self.tool("set", "b", "make", "running")
        stalled = {"make": {"reason": "no live worker"}}
        report = build_state.check_build(self.state(), stalled)
        self.assertEqual(report["problems"], 0)
        self.assertEqual(report["headers"]["process"]["counts"]["alert"], 1)
        self.assertEqual(report["headers"]["architecture"]["counts"]["alert"], 2)


class DependencyTest(CheckCase):
    def test_missing_task_and_cycle_are_problems(self):
        state = self.state()
        build_state.find_task(state, "make")["after"] = ["tidy"]
        build_state.find_task(state, "tidy")["after"] = ["make", "nowhere"]
        self.write(state)
        checks = {f["check"]: f for f in self.findings()}
        self.assertIn("tidy waits on nowhere, which does not exist", checks["after-missing"]["message"])
        self.assertIn("make -> tidy -> make", checks["after-cycle"]["message"])
        self.assertEqual(checks["after-cycle"]["level"], "problem")

    def test_done_while_waiting_on_a_not_started_or_failed_task_is_a_warning(self):
        self.tool("set", "b", "tidy", "done")
        self.tool("set", "b", "ship", "done")
        found = self.findings(check="after-open")
        self.assertEqual([f["level"] for f in found], ["warning", "warning"])
        self.assertIn("ship is done but waits on make, which is not-started", found[0]["message"])
        self.tool("set", "b", "make", "failed")
        self.assertEqual(len(self.findings(check="after-open")), 2)
        self.tool("set", "b", "make", "running")
        self.assertEqual(self.findings(check="after-open"), [])


class StaleTest(CheckCase):
    def test_now_line_behind_a_newer_status_change_is_a_warning(self):
        self.tool("set", "b", "make", "running")
        state = self.state()
        for entry in state["history"]:
            if "now" in entry:
                entry["at"] = "2026-12-01T00:00:00+08:00"
        state["history"][-1]["at"] = "2026-12-01T03:25:00+08:00"
        self.write(state)
        found = self.findings(check="stale-now")
        self.assertEqual(len(found), 1)
        self.assertIn("the now line is 3 h 25 min older than the newest station update (make at", found[0]["message"])
        self.assertIn("meta b --now", found[0]["fix"])

    def test_ten_minutes_or_less_is_fine(self):
        self.tool("set", "b", "make", "running")
        state = self.state()
        for entry in state["history"]:
            if "now" in entry:
                entry["at"] = "2026-12-01T00:00:00+08:00"
        state["history"][-1]["at"] = "2026-12-01T00:10:00+08:00"
        self.write(state)
        self.assertEqual(self.findings(check="stale-now"), [])

    def test_now_line_set_with_set_is_dated_by_that_set(self):
        self.tool("set", "b", "make", "running", "--now", "Making it")
        entry = self.state()["history"][-1]
        self.assertEqual(entry["now"], "Making it")
        self.assertEqual(build_state.now_line_at(self.state()).isoformat(), entry["at"])

    def test_now_line_with_no_dated_history_is_skipped(self):
        state = self.state()
        state["now"] = "Edited by hand"
        state["tasks"][0]["updated_at"] = "2030-01-01T00:00:00+08:00"
        self.write(state)
        self.assertEqual(self.findings(check="stale"), [])


class WorkerCheckTest(CheckCase):
    CLOCK = datetime.datetime.fromisoformat("2026-12-03T12:00:00+08:00")

    def running(self, updated_at, launch=None):
        self.tool("set", "b", "make", "running")
        state = self.state()
        task = build_state.find_task(state, "make")
        task["updated_at"] = updated_at
        task["status_at"] = updated_at
        if launch:
            task["launch"] = launch
        self.write(state)
        return self.state()

    def report(self, state, workers):
        return build_state.check_build(state, workers=workers, clock=self.CLOCK)["findings"]

    def test_running_station_with_no_update_for_two_hours_and_no_live_worker_is_a_problem(self):
        state = self.running("2026-12-03T09:30:00+08:00", {"name": "w1", "mode": "infra"})
        found = [f for f in self.report(state, {"live": set(), "launches": []}) if f["check"] == "stale-running"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["level"], "problem")
        self.assertIn("make is running with no update for 2 h 30 min and its worker w1 is gone", found[0]["message"])

    def test_live_worker_or_recent_update_is_fine(self):
        state = self.running("2026-12-03T09:30:00+08:00", {"name": "w1", "mode": "infra"})
        self.assertEqual([f for f in self.report(state, {"live": {"w1"}, "launches": []}) if f["check"] == "stale-running"], [])
        state = self.running("2026-12-03T10:30:00+08:00", {"name": "w1", "mode": "infra"})
        self.assertEqual([f for f in self.report(state, {"live": set(), "launches": []}) if f["check"] == "stale-running"], [])

    def test_unreadable_backend_skips_the_dead_worker_check(self):
        state = self.running("2026-12-03T01:00:00+08:00", {"name": "w1", "mode": "infra"})
        self.assertEqual([f for f in self.report(state, {"live": None, "launches": []}) if f["check"] == "stale-running"], [])

    def test_needs_you_whose_worker_was_replaced_is_a_problem(self):
        self.tool("set", "b", "make", "needs-you")
        state = self.state()
        task = build_state.find_task(state, "make")
        task["status_at"] = "2026-12-03T09:00:00+08:00"
        task["launch"] = {"name": "w1", "mode": "infra"}
        self.write(state)
        launches = [{"name": "w2", "build": "b", "station": "make", "started_at": "2026-12-03T10:00:00+08:00"}]
        found = [f for f in self.report(self.state(), {"live": {"w2"}, "launches": launches}) if f["check"] == "replaced-ask"]
        self.assertEqual(len(found), 1)
        self.assertIn("worker w2 started 2026-12-03T10:00:00+08:00 for the same station", found[0]["message"])

    def test_stale_flags_covers_every_open_build(self):
        self.running("2026-12-03T01:00:00+08:00", {"name": "w1", "mode": "infra"})
        flags = build_state.stale_flags({"live": set(), "launches": []}, self.CLOCK)
        self.assertEqual([(f["build"], f["check"]) for f in flags], [("b", "stale-running")])

    def test_check_command_skips_workers_with_no_workers(self):
        self.running("2026-12-03T01:00:00+08:00", {"name": "w1", "mode": "infra"})
        self.assertEqual(self.tool("check", "b", check=False).returncode, 1)
        self.assertEqual(self.tool("check", "b", "--no-workers").returncode, 0)


class LinkTest(CheckCase):
    def test_file_and_bare_local_paths_are_warnings_once_each(self):
        self.tool("link", "b", "make", "file:///Users/me/page.html", "--label", "Page")
        self.tool("link", "b", "make", "file:///Users/me/page.html", "--label", "Page again")
        self.tool("link", "b", "make", "/Users/me/notes.md")
        self.tool("link", "b", "make", "https://github.com/o/r/pull/1")
        found = self.findings(check="local-link")
        self.assertEqual([f["message"].split(" links ")[1].split(",")[0] for f in found],
                         ["file:///Users/me/page.html", "/Users/me/notes.md"])
        self.assertEqual({f["level"] for f in found}, {"warning"})


class CommandTest(CheckCase):
    def test_problem_exits_one_with_a_line_per_finding_and_a_fix(self):
        state = self.state()
        state["architecture"]["components"][2]["stations"] = []
        self.write(state)
        proc = self.tool("check", "b", check=False)
        self.assertEqual(proc.returncode, 1)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(lines[0], "b: 1 problems, 0 warnings")
        self.assertTrue(lines[1].startswith("  problem [part-unlinked] part page is new but no station builds it. fix: "))

    def test_warnings_alone_exit_zero(self):
        self.finish_all()
        proc = self.tool("check", "b")
        self.assertIn("warning [not-on-map]", proc.stdout)

    def test_all_checks_every_build_skips_archived_and_non_build_files(self):
        self.tool("init", "c", "--title", "Build C")
        self.tool("init", "old", "--title", "Old")
        self.tool("archive", "old")
        (self.dir / ".runner.json").write_text("{}")
        proc = self.tool("check", "--all")
        self.assertEqual([line for line in proc.stdout.splitlines() if not line.startswith(" ")],
                         ["b: 0 problems, 0 warnings", "c: 0 problems, 0 warnings"])

    def test_all_reports_an_unreadable_build_as_a_problem(self):
        (self.dir / "bad.json").write_text("{not json")
        proc = self.tool("check", "--all", check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("bad: 1 problems", proc.stdout)

    def test_needs_a_build_or_all(self):
        proc = self.tool("check", check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("name a build or pass --all", proc.stderr)

    def test_check_does_not_write(self):
        before = (self.dir / "b.json").read_bytes()
        self.tool("check", "b")
        self.assertEqual((self.dir / "b.json").read_bytes(), before)


class FixtureBuildTest(CheckCase):
    def test_every_station_done_but_parts_unlinked_reconciles_through_the_findings(self):
        state = self.state()
        for part in state["architecture"]["components"]:
            part["stations"] = []
        state["architecture"]["connections"][0].pop("station")
        self.write(state)
        self.finish_all()
        report = build_state.check_build(self.state())
        headers = report["headers"]
        self.assertEqual(headers["process"]["text"], "3 of 3 stations built or deployed")
        self.assertEqual(headers["architecture"]["text"], "0 of 3 parts built or deployed")
        self.assertEqual(sorted(f["check"] for f in report["findings"]),
                         ["not-on-map", "not-on-map", "not-on-map", "part-unlinked", "part-unlinked"])


if __name__ == "__main__":
    unittest.main()
