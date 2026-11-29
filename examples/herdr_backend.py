import json
import os
import subprocess
import sys

from build_control.workers import FileBackend, Refused, template_argv, launch_fields, LAUNCH_ENV, AWAIT_ENV


def hc_json(*argv):
    proc = subprocess.run(["hc", *argv], capture_output=True, text=True)
    try:
        return json.loads(proc.stdout) if proc.stdout.strip() else {
            "error": {"kind": "empty", "message": proc.stderr.strip() or f"hc exit {proc.returncode}"}}
    except json.JSONDecodeError:
        return {"error": {"kind": "bad_output", "message": (proc.stdout or proc.stderr).strip()[:200]}}


class HerdrBackend(FileBackend):
    name = "herdr"

    def info(self, worker):
        return hc_json("get", worker)

    def read_screen(self, worker):
        return subprocess.run(["hc", "read", worker, "--lines", "0"], capture_output=True, text=True).stdout

    def send(self, worker, text):
        sent = subprocess.run(["hc", "send", worker, text], capture_output=True, text=True)
        if sent.returncode != 0:
            raise Refused(f"could not send to worker {worker}: {sent.stderr.strip() or sent.returncode}")

    def retire(self, worker):
        subprocess.run(["hc", "kill", worker], capture_output=True)
        subprocess.run(["hc", "rm", worker], capture_output=True)

    def launch_argv(self, launch, cwd_override=None):
        script = os.environ.get("HERDR_DISPATCH")
        if not script:
            return template_argv(LAUNCH_ENV, launch_fields(launch, cwd_override), "start workers")
        fields = launch_fields(launch, cwd_override)
        argv = [sys.executable, script, fields["client"], launch["name"], "--task-file", launch["task_file"],
                "--billing", launch["billing"]]
        for flag in ("model", "effort", "cwd", "worktree"):
            if fields.get(flag):
                argv += [f"--{flag}", fields[flag]]
        return argv

    def await_argv(self, worker):
        script = os.environ.get("HERDR_AWAIT")
        if not script:
            return template_argv(AWAIT_ENV, {"name": worker}, "resume workers")
        return [sys.executable, script, worker]


BACKEND = HerdrBackend
