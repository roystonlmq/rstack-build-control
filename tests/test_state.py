import contextlib
import io
import unittest

from build_control import state
from tests.base import IsolatedHome


class StateTests(IsolatedHome):
    def test_default_state_dir_is_under_the_configured_home(self):
        self.assertEqual(state.state_dir(), state.workers.home() / "builds")

    def test_tasks_follow_dependencies_and_status_changes(self):
        build = self.seed_build()
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual([t["id"] for t in state.ordered_tasks(loaded)], ["report", "review"])
        self.assertFalse(state.is_ready(loaded, state.find_task(loaded, "review")))
        state.set_task(build, "report", "done", note="result: ok", by="test")
        loaded = state.read_state(state.build_path(build), build)
        self.assertTrue(state.is_ready(loaded, state.find_task(loaded, "review")))

    def test_cycles_and_unknown_dependencies_are_refused(self):
        build = self.seed_build()
        with self.assertRaises(state.BuildStateError):
            state.edit_task(build, "report", {"after": ["review"]})
        with self.assertRaises(state.BuildStateError):
            state.edit_task(build, "report", {"after": ["missing"]})

    def test_delete_then_restore_task(self):
        build = self.seed_build()
        _, entry = state.delete_task(build, "review", "test")
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual([t["id"] for t in loaded["tasks"]], ["report"])
        state.restore_trash(entry, "test")
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual(state.find_task(loaded, "review")["after"], ["report"])

    def test_delete_build_goes_to_trash_and_restores(self):
        build = self.seed_build()
        _, entry = state.delete_build(build, "test")
        self.assertFalse(state.build_path(build).exists())
        self.assertEqual(state.list_trash()[0]["entry"], entry)
        state.restore_trash(entry, "test")
        self.assertTrue(state.build_path(build).exists())

    def test_links_are_deduplicated_and_capped(self):
        build = self.seed_build()
        link = {"label": "Open PR #1", "url": "https://github.com/example-org/repo/pull/1"}
        self.assertIsNotNone(state.add_links(build, "report", [link], "test"))
        self.assertIsNone(state.add_links(build, "report", [link], "test"))

    def test_extract_links_finds_pull_requests_and_local_pages_only(self):
        text = ("see https://github.com/example-org/repo/pull/7. and /home/someone/notes/board.html "
                "and https://example.com/other")
        found = state.extract_links(text)
        self.assertEqual([link["label"] for link in found], ["Open PR #7", "Open review page (local file)"])

    def test_one_build_serves_one_client(self):
        build = self.seed_build()
        record = {"mode": "customer", "customer": "client-b", "name": "w1", "task_file": None, "billing": "api"}
        with self.assertRaises(state.BuildStateError):
            state.save_launch(build, "report", record, "test")

    def test_queue_modes(self):
        build = self.seed_build()
        state.add_task(build, "Deploy the site", "two", "ship", "Two", by="test")
        state.add_task(build, "Email the customers", "two", "mail", "Two", by="test")
        loaded = state.read_state(state.build_path(build), build)
        self.assertEqual(state.queue_mode(state.find_task(loaded, "report")), "build")
        self.assertEqual(state.queue_mode(state.find_task(loaded, "ship")), "deploy")
        self.assertIsNone(state.queue_mode(state.find_task(loaded, "mail")))

    def test_approval_requests_must_come_from_the_app(self):
        build = self.seed_build()
        state.set_task(build, "report", "needs-you", by="test")
        with self.assertRaises(state.BuildStateError):
            state.cmd_request(type("Args", (), {"kind": "approve", "mode": None, "destination": None, "build": build,
                                                "task": "report", "by": "test", "comment": None})())

    def test_link_warns_for_local_paths_and_stays_quiet_for_urls(self):
        build = self.seed_build()
        for url in ("file:///Users/me/ws/review.html", "/Users/me/ws/review.html"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(state.main(["link", build, "report", url, "--by", "t"]), 0)
            self.assertIn("local file", err.getvalue())
            self.assertIn("phone", err.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(state.main(["link", build, "report", "https://example.com/x", "--by", "t"]), 0)
        self.assertEqual(err.getvalue(), "")

    def test_cli_round_trip(self):
        self.assertEqual(state.main(["init", "cli", "--title", "CLI build", "--customer", "infra", "--by", "t"]), 0)
        self.assertEqual(state.main(["add", "cli", "first", "--phase", "p", "--title", "First step", "--by", "t"]), 0)
        self.assertEqual(state.main(["set", "cli", "first", "running", "--by", "t"]), 0)
        self.assertEqual(state.main(["show", "cli"]), 0)
        self.assertEqual(state.main(["set", "cli", "first", "bogus", "--by", "t"]), 1)


if __name__ == "__main__":
    unittest.main()
