import http.client
import json
import os
import pathlib
import threading
import unittest
import urllib.parse

from build_control import app, demo, state
from tests.base import IsolatedHome

TOKEN = "test-token"


class AppCase(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.server = app.make_server(0, TOKEN, b"key")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, method, path, body=None, token=TOKEN, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        headers = {"Host": host or f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if token:
            headers["X-Build-Token"] = token
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, raw

    def json(self, method, path, body=None, **kwargs):
        status, raw = self.call(method, path, body, **kwargs)
        return status, json.loads(raw)


class AppTests(AppCase):
    def test_page_is_served_without_a_token(self):
        status, raw = self.call("GET", "/", token=None)
        self.assertEqual(status, 200)
        self.assertIn(b"Build control", raw)

    def test_api_needs_the_token(self):
        self.assertEqual(self.call("GET", "/api/workspace", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/api/workspace", token="wrong")[0], 401)
        self.assertEqual(self.call("GET", "/api/workspace")[0], 200)

    def test_foreign_host_is_refused(self):
        self.assertEqual(self.call("GET", "/api/workspace", host="evil.example:80")[0], 403)

    def test_create_project_with_stations_then_view_it(self):
        status, made = self.json("POST", "/api/project/create",
                                 {"name": "Garden shed", "customer": "client-a", "tasks": ["Draw plans", "Order wood"]})
        self.assertEqual(status, 200)
        status, view = self.json("GET", f"/api/build?name={made['build']}")
        self.assertEqual(status, 200)
        self.assertEqual([t["title"] for t in view["state"]["tasks"]], ["Draw plans", "Order wood"])

    def test_create_project_requires_a_client_key(self):
        status, body = self.json("POST", "/api/project/create", {"name": "No client"})
        self.assertEqual(status, 400)
        self.assertIn("customer", body["error"])

    def test_comment_and_edit_a_station(self):
        _, made = self.json("POST", "/api/project/create", {"name": "Plan", "customer": "infra", "tasks": ["Step one"]})
        build = made["build"]
        status, _ = self.json("POST", "/api/task/comment", {"build": build, "task": "step-one", "text": "Use oak"})
        self.assertEqual(status, 200)
        status, _ = self.json("POST", "/api/task/edit", {"build": build, "task": "step-one", "title": "Step 1"})
        self.assertEqual(status, 200)
        _, view = self.json("GET", f"/api/build?name={build}")
        task = view["state"]["tasks"][0]
        self.assertEqual((task["title"], task["comments"][0]["text"]), ("Step 1", "Use oak"))

    def test_approval_comes_back_sealed_and_names_the_app_user(self):
        _, made = self.json("POST", "/api/project/create", {"name": "Plan", "customer": "infra", "tasks": ["Step one"]})
        build = made["build"]
        state.set_task(build, "step-one", "needs-you", by="test")
        status, body = self.json("POST", "/api/request", {"build": build, "kind": "approve", "task": "step-one"})
        self.assertEqual(status, 200)
        self.assertTrue(body["request"]["seal"])
        self.assertEqual(body["request"]["by"], app.BY)

    def test_oversized_and_non_json_bodies_are_rejected(self):
        self.assertEqual(self.json("POST", "/api/project/create", {"name": "x" * (app.MAX_BODY + 1), "customer": "a"})[0], 413)
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("POST", "/api/project/create", "{}", {"Host": f"127.0.0.1:{self.port}", "X-Build-Token": TOKEN,
                                                           "Content-Type": "text/plain"})
        self.assertEqual(conn.getresponse().status, 415)

    def test_token_file_is_created_private_and_reused(self):
        first = app.load_token()
        path = app.token_path()
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(app.load_token(), first)
        self.assertNotEqual(app.load_token(rotate=True), first)

    def test_clients_file_feeds_the_client_picker(self):
        path = os.path.join(self.tmp.name, "clients.json")
        with open(path, "w") as handle:
            json.dump({"clients": [{"key": "acme", "label": "Acme"}]}, handle)
        os.environ["BUILD_CONTROL_CLIENTS"] = path
        keys = [c["key"] for c in self.json("GET", "/api/workspace")[1]["customers"]]
        self.assertEqual(keys, ["acme", "infra"])

    def test_resume_prompt_names_a_fresh_worker_without_a_launcher_path(self):
        demo.seed()
        status, body = self.json("GET", f"/api/resume-prompt?build={demo.BUILD}&task=payment-stub")
        self.assertEqual(status, 200)
        self.assertIn("demo-payment-stub-r2", body["prompt"])
        self.assertNotIn("/home/", body["prompt"])


class DemoTests(IsolatedHome):
    def test_demo_project_shows_every_kind_of_station(self):
        demo.seed()
        view = app.build_view(demo.BUILD)
        statuses = {t["id"]: t["status"] for t in view["state"]["tasks"]}
        self.assertEqual(statuses["menu-copy"], "done")
        self.assertEqual(statuses["order-form"], "running")
        self.assertEqual(statuses["payment-stub"], "failed")
        self.assertEqual(view["lanes"]["running"][0]["worker"], demo.WORKER)
        self.assertEqual(view["lanes"]["running"][0]["line"], "Adding the pickup time picker")
        stuck = {row["task"] for row in view["lanes"]["stuck"]}
        self.assertEqual(stuck, {"delivery-fee", "payment-stub"})

    def test_demo_is_safe_to_run_twice(self):
        self.assertEqual(demo.main([]), 0)
        self.assertEqual(demo.main([]), 0)

    def test_module_entry_point_rejects_unknown_commands(self):
        from build_control import __main__ as entry
        self.assertEqual(entry.main(["nope"]), 2)


class ArchitectureApiTests(AppCase):
    ARCH = {"zones": [{"id": "z", "name": "Zone"}],
            "components": [{"id": "a", "zone": "z", "kind": "Service", "name": "A", "status": "new", "stations": ["report"]},
                           {"id": "b", "zone": "z", "kind": "Service", "name": "B"}],
            "connections": [{"from": "a", "to": "b", "label": "calls", "status": "new", "station": "report"}]}

    def setUp(self):
        super().setUp()
        self.build = self.seed_build()

    def view(self):
        return self.json("GET", f"/api/build?name={self.build}")[1]

    def put(self, body, **kwargs):
        return self.json("POST", "/api/project/architecture", body, **kwargs)

    def test_build_view_has_no_architecture_until_one_is_set(self):
        self.assertIsNone(self.view()["architecture"])

    def test_setting_an_architecture_shows_in_the_build_view_with_live_station_state(self):
        status, data = self.put({"build": self.build, "architecture": self.ARCH})
        self.assertEqual(status, 200)
        self.assertIn("architecture replaced", data["ok"])
        arch = self.view()["architecture"]
        self.assertEqual(arch["counts"]["new"], 1)
        self.assertEqual(arch["components"][0]["build"], "todo")
        state.set_task(self.build, "report", "needs-you", by="test")
        arch = self.view()["architecture"]
        self.assertEqual(arch["components"][0]["build"], "you")
        self.assertTrue(arch["connections"][0]["needs_you"])
        self.assertEqual(arch["needs_you"], 1)

    def test_bad_architecture_is_refused_and_nothing_changes(self):
        bad = {**self.ARCH, "connections": [{"from": "a", "to": "ghost", "label": "x"}]}
        status, data = self.put({"build": self.build, "architecture": bad})
        self.assertEqual(status, 400)
        self.assertIn("is not a component", data["error"])
        self.assertIsNone(self.view()["architecture"])

    def test_null_architecture_clears_it(self):
        self.put({"build": self.build, "architecture": self.ARCH})
        self.assertEqual(self.put({"build": self.build, "architecture": None})[0], 200)
        self.assertIsNone(self.view()["architecture"])

    def test_architecture_needs_a_token_and_a_known_build(self):
        self.assertEqual(self.call("POST", "/api/project/architecture", {"build": self.build, "architecture": self.ARCH}, token=None)[0], 401)
        self.assertEqual(self.call("POST", "/api/project/architecture", {"architecture": self.ARCH})[0], 400)
        self.assertEqual(self.call("POST", "/api/project/architecture", {"build": "nope", "architecture": self.ARCH})[0], 400)

    def test_page_has_the_architecture_tab(self):
        page = self.call("GET", "/", token=None)[1].decode()
        for expected in ("Architecture", "renderArchitecture", "No architecture drawn for this project yet", "arch-set"):
            self.assertIn(expected, page)


class LocalFileTests(AppCase):
    def setUp(self):
        super().setUp()
        root = pathlib.Path(os.path.realpath(self.tmp.name))
        self.allowed = root / "allowed"
        self.outside = root / "outside"
        for folder in (self.allowed / ".hidden", self.outside):
            folder.mkdir(parents=True)
        (self.allowed / "page.html").write_text("<h1>Results</h1>")
        (self.allowed / "my page.html").write_text("spaced")
        (self.allowed / ".hidden" / "x.html").write_text("hidden")
        (self.allowed / "run.settings.json").write_text("{}")
        (self.outside / "secret.html").write_text("outside")
        (self.allowed / "link.html").symlink_to(self.outside / "secret.html")
        self.local_token = self.json("GET", "/api/local-token")[1]["token"]
        os.environ[app.LOCAL_DIRS_ENV] = str(self.allowed)
        self.addCleanup(os.environ.pop, app.LOCAL_DIRS_ENV, None)

    def local(self, path, token=None, host=None):
        token = token or self.local_token
        return self.call("GET", f"/local/{urllib.parse.quote(token, safe='')}{urllib.parse.quote(str(path))}", token=None, host=host)

    def test_serves_files_inside_an_allowed_folder_with_a_sandbox(self):
        self.assertEqual(self.local(self.allowed / "page.html"), (200, b"<h1>Results</h1>"))
        self.assertEqual(self.local(self.allowed / "my page.html")[1], b"spaced")
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("GET", f"/local/{self.local_token}{self.allowed}/page.html", headers={"Host": f"127.0.0.1:{self.port}"})
        response = conn.getresponse()
        response.read()
        conn.close()
        self.assertIn("sandbox", response.getheader("Content-Security-Policy"))
        self.assertIn("text/html", response.getheader("Content-Type"))

    def test_refuses_outside_traversal_symlink_hidden_and_secret_names(self):
        for path in (self.outside / "secret.html", "/etc/hosts", f"{self.allowed}/../outside/secret.html",
                     self.allowed / "link.html", self.allowed / ".hidden" / "x.html", self.allowed / "run.settings.json"):
            self.assertEqual(self.local(path)[0], 403, path)
        self.assertEqual(self.call("GET", f"/local/{self.local_token}{self.allowed}/%2e%2e/outside/secret.html", token=None)[0], 403)
        self.assertEqual(self.local(self.allowed)[0], 403)
        self.assertEqual(self.local(self.allowed / "missing.html")[0], 404)

    def test_needs_the_token_and_the_loopback_host(self):
        self.assertEqual(self.local(self.allowed / "page.html", token="wrong")[0], 401)
        self.assertEqual(self.local(self.allowed / "page.html", host="evil.example")[0], 403)

    def test_the_app_token_does_not_open_local_files_and_the_local_token_does_not_open_the_api(self):
        self.assertEqual(self.local(self.allowed / "page.html", token=TOKEN)[0], 401)
        self.assertEqual(self.call("GET", "/api/builds", token=self.local_token)[0], 401)
        self.assertNotEqual(self.local_token, TOKEN)

    def test_page_routes_local_links_and_labels_live_parts(self):
        page = app.PAGE.read_text()
        self.assertIn("/local/${encodeURIComponent(ui.localToken)}", page)
        self.assertIn("href: linkHref(l.url)", page)
        self.assertIn("Live (existing): already running, not changed by this build", page)


if __name__ == "__main__":
    unittest.main()


class LineApiTests(AppCase):
    ARCH = {"zones": [{"id": "z", "name": "Zone"}],
            "components": [{"id": "a", "zone": "z", "kind": "Service", "name": "Part A", "status": "changed", "stations": ["report"]},
                           {"id": "c", "zone": "z", "kind": "Service", "name": "Part C"}],
            "connections": [{"from": "a", "to": "c", "label": "calls"}]}

    def setUp(self):
        super().setUp()
        self.build = self.seed_build()
        status, data = self.json("POST", "/api/project/architecture", {"build": self.build, "architecture": self.ARCH})
        self.assertEqual(status, 200, data)

    def line(self):
        return self.json("GET", f"/api/build?name={self.build}")[1]["line"]

    def test_build_view_carries_the_line_states(self):
        state.set_task(self.build, "report", "failed", note="failed: broke", by="test")
        line = self.line()
        self.assertEqual(line["steps"]["report"]["state"], "alert")
        self.assertEqual(line["steps"]["review"]["state"], "planned")
        self.assertEqual(line["parts"]["a"]["state"], "alert")
        self.assertIn("report", line["alerts"])

    def test_task_add_and_edit_link_parts_and_refuse_unknown_ones(self):
        status, data = self.json("POST", "/api/task/add", {"build": self.build, "title": "Wire it", "parts": ["c"]})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.line()["steps"]["wire-it"]["parts"], ["c"])
        status, data = self.json("POST", "/api/task/edit", {"build": self.build, "task": "review", "parts": ["a", "c"]})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.line()["steps"]["review"]["parts"], ["a", "c"])
        status, data = self.json("POST", "/api/task/edit", {"build": self.build, "task": "review", "parts": ["ghost"]})
        self.assertEqual(status, 400)
        self.assertIn("unknown part ghost", data["error"])
