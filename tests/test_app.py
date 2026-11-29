import http.client
import json
import os
import threading
import unittest

from build_control import app, demo, state
from tests.base import IsolatedHome

TOKEN = "test-token"


class AppTests(IsolatedHome):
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
        self.assertEqual(self.json("POST", "/api/project/create", {"name": "x" * 20_000, "customer": "a"})[0], 413)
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


if __name__ == "__main__":
    unittest.main()
