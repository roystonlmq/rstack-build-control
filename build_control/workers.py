import contextlib
import importlib
import json
import os
import pathlib
import shlex

BACKEND_ENV = "BUILD_CONTROL_BACKEND"
LAUNCH_ENV = "BUILD_CONTROL_LAUNCH"
AWAIT_ENV = "BUILD_CONTROL_AWAIT"
WORKERS_ENV = "BUILD_CONTROL_WORKERS_DIR"
HOME_ENV = "BUILD_CONTROL_HOME"


class Refused(Exception):
    pass


def home():
    return pathlib.Path(os.environ.get(HOME_ENV) or "~/.rstack-build-control").expanduser()


def workers_dir():
    override = os.environ.get(WORKERS_ENV)
    return pathlib.Path(override).expanduser() if override else home() / "workers"


def status_of(info):
    status = info.get("status")
    return status if isinstance(status, dict) else {"state": status}


def not_found(name):
    return {"error": {"kind": "not_found", "message": f"worker {name} not_found"}}


class FileBackend:
    """Workers are plain files in the workers directory.

    <name>.json         {"state": "live", "status": {"state": "working", "msg": ""}}
    <name>.last.txt     the worker's latest screen or log text
    <name>.inbox.txt    messages sent to the worker, one per line
    <name>.launch.json  optional launch record: {"name": ..., "task": ..., "waiter_pid": ...}

    Any agent or script can write these files. Starting and resuming workers needs
    a launcher command, set with BUILD_CONTROL_LAUNCH and BUILD_CONTROL_AWAIT.
    """

    name = "files"

    def info(self, worker):
        path = workers_dir() / f"{worker}.json"
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return not_found(worker)
        except (OSError, ValueError) as exc:
            return {"error": {"kind": "bad_file", "message": str(exc)}}
        return data if isinstance(data, dict) else not_found(worker)

    def last_screen(self, worker):
        return (workers_dir() / f"{worker}.last.txt").read_text(errors="replace")

    def read_screen(self, worker):
        return self.last_screen(worker)

    def send(self, worker, text):
        try:
            with open(workers_dir() / f"{worker}.inbox.txt", "a") as inbox:
                inbox.write(text.replace("\n", " ") + "\n")
        except OSError as exc:
            raise Refused(f"could not send to worker {worker}: {exc.strerror or exc}")

    def retire(self, worker):
        for suffix in (".json", ".inbox.txt"):
            with contextlib.suppress(FileNotFoundError):
                (workers_dir() / f"{worker}{suffix}").unlink()

    def launch_records(self):
        for path in sorted(workers_dir().glob("*.launch.json")):
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(record, dict) and isinstance(record.get("name"), str):
                yield record

    def waiter_pid(self, worker):
        path = workers_dir() / f"{worker}.launch.json"
        with contextlib.suppress(OSError, ValueError, AttributeError):
            return json.loads(path.read_text()).get("waiter_pid")
        return None

    def pid_is_waiter(self, pid):
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def launch_argv(self, launch, cwd_override=None):
        return template_argv(LAUNCH_ENV, launch_fields(launch, cwd_override), "start workers")

    def await_argv(self, worker):
        return template_argv(AWAIT_ENV, {"name": worker}, "resume workers")


def launch_fields(launch, cwd_override=None):
    infra = launch.get("mode") == "infra"
    fields = {"client": "--infra" if infra else launch.get("customer") or "", "name": launch["name"],
              "task_file": launch.get("task_file") or "", "billing": launch.get("billing") or "",
              "model": launch.get("model") or "", "effort": launch.get("effort") or "", "cwd": "", "worktree": ""}
    if cwd_override:
        fields["cwd"] = cwd_override
    elif launch.get("worktree"):
        fields["worktree"] = launch["worktree"]
    elif launch.get("cwd"):
        fields["cwd"] = launch["cwd"]
    return fields


def template_argv(env_name, fields, purpose):
    template = os.environ.get(env_name)
    if not template:
        raise Refused(f"no launcher is configured, so the app cannot {purpose}: set {env_name} to a command "
                      "template (see README, Workers) or use a backend that starts workers")
    argv = []
    for token in shlex.split(template):
        if token.startswith("{") and token.endswith("}") and token.count("{") == 1:
            value = fields.get(token[1:-1], "")
            if value:
                argv.append(value)
            continue
        argv.append(token.format_map({**{key: "" for key in ("client", "name", "task_file", "billing", "model",
                                                             "effort", "cwd", "worktree")}, **fields}))
    return argv


_backend = None


def load_backend(spec):
    if not spec:
        return FileBackend()
    module_name, _, attribute = spec.partition(":")
    found = getattr(importlib.import_module(module_name), attribute or "BACKEND")
    return found() if isinstance(found, type) else found


def backend():
    global _backend
    if _backend is None:
        _backend = load_backend(os.environ.get(BACKEND_ENV))
    return _backend


def use(replacement):
    global _backend
    _backend = replacement
