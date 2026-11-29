from build_control import app, demo, runner, state
from tests.base import IsolatedHome


class WaitingTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        demo.seed()
        self.view = app.build_view(demo.BUILD)

    def group(self, task):
        return next(g for g in self.view["lanes"]["waiting"] if g["task"] == task)

    def test_a_running_root_groups_the_stations_behind_it(self):
        group = self.group("order-form")
        self.assertEqual((group["label"], group["state"], group["action"]),
                         ("Waiting on Build the order form (running)", "running", False))
        self.assertEqual([i["task"] for i in group["items"]], ["confirmation-email"])
        found = self.view["explain"]["confirmation-email"]
        self.assertEqual(found["why"], f"Waits on Build the order form (running, worker {demo.WORKER}).")
        self.assertEqual(found["unblock"], "Comes to you when Build the order form finishes.")

    def test_a_held_station_heads_its_own_group_with_its_dependents(self):
        group = self.group("staging-check")
        self.assertEqual((group["label"], group["reason"], group["action"]),
                         ("Held until the staging browser is free", "two checks tried to drive the same staging browser", True))
        self.assertEqual([i["task"] for i in group["items"]], ["go-live", "announce"])
        self.assertEqual(self.view["explain"]["staging-check"]["state"], "held")
        announce = self.view["explain"]["announce"]
        self.assertEqual(announce["root"]["path"], ["go-live", "staging-check"])
        self.assertEqual(announce["unblock"], "Needs the hold on Check the staging site released.")

    def test_a_held_station_cannot_start_until_it_is_released(self):
        self.assertEqual(self.view["actions"]["tasks"]["staging-check"], [])
        self.assertTrue(self.view["actions"]["blocked"]["staging-check"].startswith("Held until the staging browser is free"))
        state.release_task(demo.BUILD, "staging-check", by="test")
        released = state.read_state(state.build_path(demo.BUILD), demo.BUILD)
        task = state.find_task(released, "staging-check")
        self.assertEqual(state.station_state(released, task), "waiting")
        self.assertNotIn("hold", task)

    def test_running_and_finished_stations_have_no_explanation(self):
        self.assertNotIn("order-form", self.view["explain"])
        self.assertNotIn("menu-copy", self.view["explain"])
        self.assertEqual(self.view["explain"]["delivery-fee"]["why"], "It is your decision; no worker runs it.")
        self.assertEqual(self.view["explain"]["delivery-fee"]["unblock"], "Make the call, then approve it here.")

    def test_hold_needs_a_reason_and_an_open_task(self):
        with self.assertRaises(state.BuildStateError):
            state.hold_task(demo.BUILD, "order-form", "  ")
        with self.assertRaises(state.BuildStateError):
            state.hold_task(demo.BUILD, "menu-copy", "too late")
        with self.assertRaises(state.BuildStateError):
            state.release_task(demo.BUILD, "order-form")

    def test_the_runner_leaves_a_queued_request_pending_while_its_task_is_held(self):
        held = state.read_state(state.build_path(demo.BUILD), demo.BUILD)
        loop = runner.Runner(poll=0.05, key=b"key")
        loop.states = {demo.BUILD: held}
        self.assertFalse(loop.dependencies_done(demo.BUILD, {"kind": "start", "task": "staging-check"}))
