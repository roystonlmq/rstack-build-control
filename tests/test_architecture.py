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
    "baseline": "v1",
    "sources": ["repo README"],
    "zones": [{"id": "edge", "name": "Edge", "sub": "Where users arrive"}, {"id": "core", "name": "Core", "width": 2}],
    "components": [
        {"id": "gate", "zone": "edge", "kind": "Service", "name": "Gate", "status": "existing"},
        {"id": "poller", "zone": "core", "kind": "Service", "name": "Poller", "status": "new", "what": "Reads alerts",
         "delta": "New in v2", "stations": ["build", "ship"]},
        {"id": "old", "zone": "core", "kind": "Service", "name": "Old check", "status": "retired", "stations": ["retire"]},
    ],
    "connections": [
        {"from": "gate", "to": "poller", "label": "starts", "status": "new", "station": "build"},
        {"from": "poller", "to": "old", "label": "replaces", "status": "retired"},
        {"from": "gate", "to": "old", "label": "calls"},
    ],
}


class ArchitectureCase(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.tool("init", "b", "--title", "Build B", "--customer", "infra")
        self.tool("add", "b", "build", "--phase", "one", "--title", "Build it")
        self.tool("add", "b", "ship", "--phase", "two", "--title", "Ship it")
        self.tool("add", "b", "retire", "--phase", "two", "--title", "Retire it")

    def tool(self, *args, stdin=None, check=True):
        proc = subprocess.run([sys.executable, "-m", "build_control", "state", *args], cwd=ROOT,
                              env={**os.environ, "BUILD_STATE_BY": "tester"}, capture_output=True, text=True, input=stdin)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def state(self):
        return json.loads(build_state.build_path("b").read_text())

    def seed(self):
        self.tool("arch-set", "b", "--file", "-", stdin=json.dumps(ARCH))

    def refuses(self, *args, needle):
        proc = self.tool(*args, check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(needle, proc.stderr)
        return proc


class SetTest(ArchitectureCase):
    def test_set_stores_normalized_architecture_and_bumps_revision(self):
        before = self.state()["revision"]
        self.seed()
        state = self.state()
        self.assertEqual(state["revision"], before + 1)
        arch = state["architecture"]
        self.assertEqual([z["column"] for z in arch["zones"]], [1, 2])
        self.assertEqual(arch["zones"][1]["width"], 2)
        self.assertEqual(arch["connections"][2]["status"], "existing")
        self.assertEqual(state["history"][-1]["event"], "architecture")

    def test_set_reads_a_file(self):
        path = pathlib.Path(self.tmp.name) / "arch.json"
        path.write_text(json.dumps(ARCH))
        self.tool("arch-set", "b", "--file", str(path))
        self.assertIn("architecture", self.state())

    def test_set_refuses_bad_input_and_leaves_the_build_untouched(self):
        self.seed()
        before = self.state()
        cases = {
            "unknown station": ({"zones": ARCH["zones"], "components": [{**ARCH["components"][0], "stations": ["nope"]}]}, "unknown station nope"),
            "unknown zone": ({"zones": ARCH["zones"], "components": [{**ARCH["components"][0], "zone": "zzz"}]}, "unknown zone"),
            "bad status": ({"zones": ARCH["zones"], "components": [{**ARCH["components"][0], "status": "maybe"}]}, "unknown status"),
            "dangling connection": ({"zones": ARCH["zones"], "components": ARCH["components"][:1],
                                     "connections": [{"from": "gate", "to": "ghost", "label": "x"}]}, "is not a component"),
            "duplicate component": ({"zones": ARCH["zones"], "components": [ARCH["components"][0]] * 2}, "duplicate component"),
            "unknown field": ({"zones": [], "colour": "red"}, "unknown field"),
        }
        for name, (raw, needle) in cases.items():
            with self.subTest(name):
                proc = self.tool("arch-set", "b", "--file", "-", stdin=json.dumps(raw), check=False)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(needle, proc.stderr)
        self.assertEqual(self.state(), before)

    def test_set_refuses_unreadable_json(self):
        proc = self.tool("arch-set", "b", "--file", "-", stdin="{nope", check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("cannot read architecture JSON", proc.stderr)

    def test_clear_removes_it(self):
        self.seed()
        self.tool("arch-clear", "b")
        self.assertNotIn("architecture", self.state())
        self.refuses("arch-clear", "b", needle="has no architecture")

    def test_show_prints_the_stored_json(self):
        self.refuses("arch-show", "b", needle="has no architecture")
        self.seed()
        shown = json.loads(self.tool("arch-show", "b").stdout)
        self.assertEqual(shown, self.state()["architecture"])


class EditTest(ArchitectureCase):
    def test_zone_part_and_link_commands_build_an_architecture_step_by_step(self):
        self.tool("arch-zone", "b", "edge", "--name", "Edge", "--sub", "Users")
        self.tool("arch-zone", "b", "core", "--name", "Core", "--column", "2", "--width", "2", "--span", "2")
        self.tool("arch-part", "b", "gate", "--zone", "edge", "--name", "Gate", "--kind", "Service")
        self.tool("arch-part", "b", "poller", "--zone", "core", "--name", "Poller", "--kind", "Service", "--status", "new",
                  "--stations", "build,ship")
        self.tool("arch-link", "b", "gate", "poller", "--label", "starts", "--status", "new", "--station", "build")
        arch = self.state()["architecture"]
        self.assertEqual([z["id"] for z in arch["zones"]], ["edge", "core"])
        self.assertEqual(arch["zones"][1]["span"], 2)
        self.assertEqual(arch["components"][1]["stations"], ["build", "ship"])
        self.assertEqual(arch["connections"][0]["station"], "build")

    def test_part_update_changes_only_the_fields_passed(self):
        self.seed()
        self.tool("arch-part", "b", "poller", "--status", "changed")
        poller = self.state()["architecture"]["components"][1]
        self.assertEqual((poller["status"], poller["what"], poller["stations"]), ("changed", "Reads alerts", ["build", "ship"]))

    def test_link_update_keeps_one_connection_per_pair(self):
        self.seed()
        self.tool("arch-link", "b", "gate", "poller", "--label", "wakes", "--status", "changed")
        links = [c for c in self.state()["architecture"]["connections"] if (c["from"], c["to"]) == ("gate", "poller")]
        self.assertEqual([(c["label"], c["status"], c["station"]) for c in links], [("wakes", "changed", "build")])

    def test_part_in_missing_zone_or_with_missing_station_is_refused(self):
        self.seed()
        self.refuses("arch-part", "b", "extra", "--zone", "nope", "--name", "X", "--kind", "Service", needle="unknown zone")
        self.refuses("arch-part", "b", "poller", "--stations", "ghost", needle="unknown station ghost")

    def test_rm_drops_a_part_and_its_connections(self):
        self.seed()
        self.tool("arch-rm", "b", "old")
        arch = self.state()["architecture"]
        self.assertEqual([c["id"] for c in arch["components"]], ["gate", "poller"])
        self.assertEqual(len(arch["connections"]), 1)
        self.refuses("arch-rm", "b", "old", needle="unknown component")

    def test_unlink_and_rm_zone(self):
        self.seed()
        self.tool("arch-unlink", "b", "gate", "old")
        self.assertEqual(len(self.state()["architecture"]["connections"]), 2)
        self.refuses("arch-unlink", "b", "gate", "old", needle="no connection")
        self.refuses("arch-rm-zone", "b", "core", needle="still holds")
        self.tool("arch-rm", "b", "poller")
        self.tool("arch-rm", "b", "old")
        self.tool("arch-rm-zone", "b", "core")
        self.assertEqual([z["id"] for z in self.state()["architecture"]["zones"]], ["edge"])

    def test_deleting_a_station_removes_it_from_the_architecture(self):
        self.seed()
        self.tool("add", "b", "extra", "--phase", "two", "--title", "Extra")
        self.tool("arch-part", "b", "gate", "--stations", "extra")
        build_state.delete_task("b", "extra", "tester")
        self.assertEqual(self.state()["architecture"]["components"][0]["stations"], [])


class ViewTest(ArchitectureCase):
    def view(self):
        return build_state.architecture_view(self.state())

    def test_no_architecture_gives_no_view(self):
        self.assertIsNone(self.view())

    def test_counts_and_line_numbers_follow_the_chart(self):
        self.seed()
        view = self.view()
        self.assertEqual(view["counts"], {"new": 1, "changed": 0, "retired": 1, "existing": 1, "connections": 2})
        poller = next(c for c in view["components"] if c["id"] == "poller")
        self.assertEqual(poller["lines"], [1, 2])
        self.assertEqual([s["line"] for s in poller["station_list"]], [1, 2])
        link = view["connections"][0]
        self.assertEqual(link["line"], 1)

    def test_part_state_is_the_most_urgent_station_state_and_stays_live(self):
        self.seed()
        self.assertEqual({c["id"]: c["build"] for c in self.view()["components"]}, {"gate": None, "poller": "todo", "old": "todo"})
        self.tool("set", "b", "build", "done")
        self.tool("set", "b", "ship", "done")
        self.assertEqual(self.view()["components"][1]["build"], "built")
        self.tool("set", "b", "ship", "needs-you")
        view = self.view()
        self.assertEqual(view["components"][1]["build"], "you")
        self.assertEqual(view["needs_you"], 1)
        self.tool("set", "b", "build", "needs-you")
        self.assertTrue(self.view()["connections"][0]["needs_you"])
        self.tool("set", "b", "build", "failed")
        self.assertEqual(self.view()["components"][1]["build"], "you")
        self.tool("set", "b", "ship", "skipped")
        self.assertEqual(self.view()["components"][1]["build"], "failed")

    def test_skipped_only_stations_read_as_skipped(self):
        self.seed()
        self.tool("set", "b", "retire", "skipped")
        self.assertEqual(self.view()["components"][2]["build"], "skipped")
