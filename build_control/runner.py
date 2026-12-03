#!/usr/bin/env python3
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time

from . import state as build_state
from . import workers
from .workers import Refused

HERE = pathlib.Path(__file__).resolve().parent
PACKAGE_ROOT = HERE.parent
RUNNER = "build runner"
EXIT_STATUS = {0: "done", 3: "blocked"}
MARKER_STATUS = (("result:", "done"), ("needs input:", "blocked"), ("failed:", "failed"))
MARKER_RE = re.compile(r"^(result|needs input|failed):")
KILLABLE = ("blocked", "error")
HEARTBEAT = ".runner.json"
LOCK = ".runner.lock"
DEFAULT_POLL = 2.0
DEFAULT_MAX = 2
BUILD_RULES = (
    "This is a build job. Build this task only: write the code or config, test it, and open a PR; merge it once "
    "checks pass where the repo's rules allow. Never deploy, promote, change production flags, delete data, or "
    "message anyone outside the team. If the task needs any of those, stop and end with `needs input:` "
    "naming the step."
)
DEPLOY_RULES = (
    "This is a deploy job for a change that is already built. Deploy only that change, to only the destination "
    "named in the approval line, and to no other destination.\n"
    "1. Before deploying, take a backup or write down the exact rollback step.\n"
    "2. Deploy.\n"
    "3. Verify the change on the destination and report what you checked and what you saw.\n"
    "4. If the check fails, roll back, confirm the rollback, mark the task failed with "
    "`{set_failed}`, and end with `failed:`.\n"
    "Even with this approval, never delete data, never message anyone outside the team, and never touch "
    "any other destination. If any of those is needed, stop and end with `needs input:` naming the step."
)


PROBE_SECONDS = 10.0
SETTLE_EVERY = 10.0
PROBE_MESSAGE_LIMIT = 80
LINE_LIMIT = 160
FINAL_RE = re.compile(r"^\W*(result|needs input|failed):\s*(.*)$")
FINAL_STATUS = {"result": "done", "needs input": "needs-you", "failed": "failed"}
NOW_RE = re.compile(r"^\W*now:\s*(.+?)\s*$")
NOW_LIMIT = 200
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
JUNK_RE = re.compile("[\u2500-\u259f\u2800-\u28ff\ue000-\uf8ff\U000f0000-\U0010ffff]")
STATUS_TOKEN_RE = re.compile(r"(?<![\w-])status=(done|pass|failed|fail|blocked|needs-you)(?![\w-])", re.I)
TOKEN_STATUS = {"done": "done", "pass": "done", "failed": "failed", "fail": "failed", "blocked": "blocked",
                "needs-you": "needs-you"}
MISSED_RE = re.compile(r"\b(?:(?:pass\s+)?bar\s+(?:was\s+|is\s+)?(?:missed|not\s+met)|missed\s+the\s+(?:pass\s+)?bar"
                       r"|did\s+not\s+(?:meet|clear|pass)\s+the\s+(?:pass\s+)?bar"
                       r"|(?:run|build|launch|test\s+run)(?:\s+\d+[a-z]?)?\s+(?:was\s+|is\s+|got\s+)?blocked)\b", re.I)
SCORE_RE = re.compile(r"(?<![\w=/-])([a-z][a-z0-9_-]{0,31})=(\d{1,6}(?:/\d{1,6})?%?)(?![\w/])", re.I)
RUN_LABEL_RE = re.compile(r"\brun\s+(\d+[a-z]?)\b", re.I)
RUN_STATUS = {"done": "pass", "failed": "fail", "blocked": "blocked", "needs-you": "blocked"}
STATUS_WORD = {"done": "done", "failed": "failed", "blocked": "blocked", "needs-you": "needs you"}
SUMMARY_LIMIT = 220
RESULT_LIMIT = 600
CHROME_RE = re.compile(r"⏵⏵|shift\+tab|usage-meter|ctx left|/effort|📁|^\[ ↩|^[\s─━╭╮╰╯│>❯]*$")
STEP_RE = re.compile(r"^[⏺●]\s*(.+)$")
_probe_cache = {}
_probe_lock = threading.Lock()


def probe_message(text):
    text = str(text or "")
    if "not_found" in text or "not found" in text.lower():
        return "terminal gone"
    first = text.strip().splitlines()[0] if text.strip() else "no terminal"
    return first if len(first) <= PROBE_MESSAGE_LIMIT else first[:PROBE_MESSAGE_LIMIT - 1] + "…"


def screen_lines(screen):
    return [re.sub(r"\s*│\s*$", "", line).strip() for line in (screen or "").splitlines()]


def clipped(text):
    return text if len(text) <= LINE_LIMIT else text[:LINE_LIMIT - 1] + "…"


def current_line(screen):
    lines = [line for line in screen_lines(screen) if line and not CHROME_RE.search(line)]
    step = next((STEP_RE.match(line).group(1) for line in reversed(lines) if STEP_RE.match(line)), None)
    return clipped(step or (lines[-1] if lines else ""))


def clean(text):
    return " ".join(JUNK_RE.sub(" ", text or "").split()).rstrip(" |")


def line_status(marker, line):
    token = STATUS_TOKEN_RE.search(line)
    if token:
        return TOKEN_STATUS[token.group(1).lower()]
    status = FINAL_STATUS[marker]
    return "failed" if status == "done" and MISSED_RE.search(line) else status


def final_marker(screen):
    lines = screen_lines(screen)
    for index in range(len(lines) - 1, -1, -1):
        found = FINAL_RE.match(lines[index])
        if not found or not found.group(2) or found.group(2).startswith("<"):
            continue
        parts = [found.group(2)]
        for following in lines[index + 1:]:
            if not following or CHROME_RE.search(following) or FINAL_RE.match(following):
                break
            parts.append(following)
        line = clean(f"{found.group(1)}: {' '.join(parts)}")[:RESULT_LIMIT]
        return {"line": line, "status": line_status(found.group(1), line), "now": now_above(lines[:index])}
    return None


def scores_in(line):
    return {key.lower(): value for key, value in SCORE_RE.findall(line) if key.lower() != "status"}


def stamp(moment):
    return moment.strftime("%d/%m %H:%M")


def now_summary(task, found, worker, moment):
    if found.get("now"):
        return f"{stamp(moment)}: {found['now']}"[:SUMMARY_LIMIT]
    text = found["line"].split(":", 1)[1].strip() if ":" in found["line"] else found["line"]
    return f"{stamp(moment)}: {task['title']} {STATUS_WORD[found['status']]} ({worker}). {text}"[:SUMMARY_LIMIT].rstrip()


def run_of(found):
    scores = scores_in(found["line"])
    if not scores:
        return None
    label = RUN_LABEL_RE.search(found["line"])
    return {"label": f"Run {label.group(1)}" if label else None, "status": RUN_STATUS[found["status"]],
            "result": found["line"], "scores": dict(list(scores.items())[:build_state.SCORE_LIMIT])}


def now_above(lines):
    above = next((line for line in reversed(lines) if line.strip()), "")
    found = NOW_RE.match(above)
    if not found:
        return None
    return CONTROL_RE.sub("", found.group(1))[:NOW_LIMIT].strip() or None


def probe_worker(name, fresh=False):
    with _probe_lock:
        cached = _probe_cache.get(name)
        if cached and not fresh and time.monotonic() - cached[0] < PROBE_SECONDS:
            return cached[1]
    try:
        info = workers.backend().info(name)
    except (OSError, ValueError) as exc:
        info = {"error": {"kind": "backend", "message": str(exc)}}
    if info.get("error"):
        found = {"live": False, "state": None, "msg": probe_message(info["error"].get("message")), "line": "", "marker": None}
    elif info.get("state") != "live":
        found = {"live": False, "state": info.get("state"), "msg": f"terminal {info.get('state') or 'gone'}", "line": "",
                 "marker": None}
    else:
        status = workers.status_of(info)
        try:
            screen = workers.backend().read_screen(name)
        except (OSError, Refused):
            screen = ""
        found = {"live": True, "state": status.get("state"), "msg": status.get("msg") or "", "line": current_line(screen),
                 "marker": final_marker(screen)}
    with _probe_lock:
        _probe_cache[name] = (time.monotonic(), found)
    return found


def last_screen_marker(name, since):
    path = workers.workers_dir() / f"{name}.last.txt"
    try:
        if since and path.stat().st_mtime < datetime.datetime.fromisoformat(since).timestamp():
            return None
        found = final_marker(workers.backend().last_screen(name))
    except (OSError, ValueError):
        return None
    return {**found, "source": str(path)} if found else None


def finished_result(task, found):
    name = task["launch"]["name"]
    if found["live"] and found["state"] == "done" and found.get("marker"):
        return {**found["marker"], "source": f"screen of {name}"}
    if not found["live"]:
        return last_screen_marker(name, task.get("status_at") or task.get("updated_at"))
    return None


SCREEN_TAIL_LINES = 80
WORKER_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,31}")
LINKABLE = ("running", "needs-you", "blocked", "failed")


def screen_text(name):
    try:
        return workers.backend().last_screen(name)
    except OSError:
        return ""


def station_links(task):
    result_line = (task.get("result") or {}).get("line")
    found = build_state.extract_links(f"{result_line or ''}\n{task.get('note') or ''}")
    launch = task.get("launch")
    if launch:
        lines = screen_lines(screen_text(launch["name"]))
        tail = build_state.extract_links("\n".join(lines[-SCREEN_TAIL_LINES:]))
        found = build_state.merge_links(found, tail)
    return found


def launch_records():
    return workers.backend().launch_records()


def name_stems(name):
    base = re.sub(r"-r\d+$", "", name)
    prefix = base.rsplit("-", 1)[0]
    return {base} | ({prefix} if "-" in prefix else set())


def continues_worker(previous, name):
    return bool(previous) and bool(name_stems(previous) & name_stems(name))


def names_station(record, build, task):
    text = record.get("task") or ""
    if re.search(rf"\btask[: ]+{re.escape(task['id'])}\b", text) and build in text:
        return True
    shares_link = any(link["url"] in text for link in task.get("links", []) if link["url"].startswith("https://"))
    return shares_link and continues_worker((task.get("launch") or {}).get("name"), record["name"])


def worker_candidates(state, task, records):
    prose = f"{task.get('note') or ''} {(task.get('result') or {}).get('line') or ''}"
    named = WORKER_TOKEN_RE.findall(prose)
    ordered = [name for name in named if name in records]
    ordered += [name for name, record in records.items() if names_station(record, state["build"], task)]
    return list(dict.fromkeys(ordered))


def needs_worker(task, probe):
    if task["status"] not in LINKABLE:
        return False
    launch = task.get("launch")
    return not launch or not probe(launch["name"])["live"]


def unwatched_running(state):
    busy = {r["task"] for r in build_state.active_requests(state)}
    return [t for t in state["tasks"] if t["status"] == "running" and t.get("launch") and t["id"] not in busy]


class RunnerBusy(Exception):
    pass


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def dispatch_argv(launch, cwd_override=None):
    return workers.backend().launch_argv(launch, cwd_override)


def restart_cwd(launch):
    if not launch.get("worktree"):
        return None
    existing = pathlib.Path(launch["worktree"]) / ".claude" / "worktrees" / launch["name"]
    return str(existing) if existing.exists() else None


def marker_line(log):
    try:
        lines = pathlib.Path(log).read_text(errors="replace").splitlines()
    except OSError:
        return None
    line = next((line.strip() for line in reversed(lines) if MARKER_RE.match(line.strip())), None)
    return re.sub(r"\s*│\s*", " ", line).strip() if line else None


def status_from_marker(line):
    return next((status for prefix, status in MARKER_STATUS if line and line.startswith(prefix)), "failed")


SEALED_FIELDS = ("kind", "task", "by", "at", "mode", "destination", "approved_by", "approved_at")


def seal(key, build, request):
    message = json.dumps([build, *(request.get(field) for field in SEALED_FIELDS)])
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def sealed_by(key, build, request):
    return bool(key) and hmac.compare_digest(str(request.get("seal") or ""), seal(key, build, request))


def pid_alive(pid):
    return workers.backend().pid_is_waiter(pid)


def tool_command(*words):
    prefix = f"BUILD_STATE_DIR={build_state.state_dir()} " if os.environ.get("BUILD_STATE_DIR") else ""
    return prefix + " ".join(["python3", "-m", "build_control", "state", *words])


def approval_line(request):
    return (f"Approval: {request['approved_by']} approved deploying this change to {request['destination']} at "
            f"{request['approved_at']} by pressing Queue deploy (build request {request['id']}). This is prior "
            f"approval for that one destination only.")


def comment_lines(comments):
    return [f"- {c['at']} {c['by']}: {c['text']}" for c in comments]


def failure_line(state, task):
    fail = task.get("fail")
    if not fail:
        return None
    if fail["next"] == build_state.FAIL_END:
        return f"If it fails: {fail['label']}. Then stop and report."
    titles = {t["id"]: t["title"] for t in state["tasks"]}
    return f"If it fails: {fail['label']}. Then go back to {titles.get(fail['next'], fail['next'])} ({fail['next']})."


def context_lines(state, task, request):
    build, task_id = state["build"], task["id"]
    lines = [f"Build: {state['title']} ({build})"]
    if state.get("goal"):
        lines.append(f"Goal: {state['goal']}")
    if state.get("now"):
        lines.append(f"Now: {state['now']}")
    lines.append(f"Task: {task['title']} ({task_id})")
    if task.get("description"):
        lines.append(f"What it does: {task['description']}")
    if task.get("note"):
        lines.append(f"Note: {task['note']}")
    titles = {t["id"]: t for t in state["tasks"]}
    deps = [titles[ref] for ref in task.get("after", []) if ref in titles]
    if deps:
        lines.append("Comes after:")
        lines += [f"- {d['title']} ({d['id']}): {d['status']}" + (f", {d['note']}" if d.get("note") else "") for d in deps]
    unblocks = [t for t in state["tasks"] if task_id in t.get("after", [])]
    if unblocks:
        lines.append("Unblocks: " + "; ".join(f"{t['title']} ({t['id']})" for t in unblocks))
    if failure_line(state, task):
        lines.append(failure_line(state, task))
    if request.get("comment"):
        lines.append(f"Reviewer's comment: {request['comment']}")
    if state.get("plan"):
        lines.append(f"Plan or diagram: {state['plan']}")
    if task.get("comments"):
        lines.append("Comments on this task, oldest first. They steer this work; follow the newest when they disagree:")
        lines += comment_lines(task["comments"])
    return lines


def station_lines(state, task):
    build, task_id = state["build"], task["id"]
    return [
        "Update your station as you go; your last line also updates it.",
        f"- progress or blocker: `{tool_command('set', build, task_id, 'running', '--note', repr('<one line>'))}`",
        f"- PR or page: `{tool_command('link', build, task_id, '<url>', '--label', repr('<label>'))}`",
        f"- follow-up work you find: `{tool_command('add', build, '<new-id>', '--phase', task['phase'], '--title', repr('<title>'), '--after', task_id)}`",
        f"- read the whole build: `{tool_command('show', build)}`",
        "Your last line maps onto the station: result: -> done, needs input: -> needs you, failed: -> failed. "
        "A result: that says the bar was missed or the run was blocked counts as failed; `status=done|failed|blocked|needs-you` "
        "in the line overrides the prefix.",
        "Write test scores as name=value in that line (for example `result: Run 8 practice=26/26 unseen=7/7 serious=0, "
        "bar met`); the runner then records a run on the build's timeline. Record a run yourself with "
        f"`{tool_command('run', build, task_id, '--label', repr('Run N'), '--status', 'pass|fail|blocked', '--result', repr('<line>'), '--scores', 'name=value')}`.",
        "The runner sets the build's now line from your last line. To word it yourself, put `now: <one line>` on its own "
        "line just above it.",
    ]


def queued_brief(state, task, request):
    build, task_id = state["build"], task["id"]
    lines = context_lines(state, task, request)
    lines.append("")
    if request.get("mode") == "deploy":
        lines.append(approval_line(request))
        lines.append("")
        lines.append(DEPLOY_RULES.format(set_failed=tool_command("set", build, task_id, "failed", "--note", "'<what failed>'")))
    else:
        lines.append(BUILD_RULES)
    lines.append("")
    lines.append(f"When done, run `{tool_command('set', build, task_id, 'done', '--note', repr('<one line>'))}` "
                 f"and link any PR with `{tool_command('link', build, task_id, '<url>', '--label', repr('PR #<n>'))}`.")
    lines += ["", *station_lines(state, task)]
    return "\n".join(lines) + "\n"


def worker_name(build, task_id):
    full = re.sub(r"[^a-z0-9_-]", "-", f"{build}-{task_id}")
    if len(full) <= 32:
        return full
    return f"{full[:25].strip('-_')}-{hashlib.sha256(full.encode()).hexdigest()[:6]}"


def queued_launch(state, task, brief_path, billing, mode):
    customer = state["customer"]
    return {
        "queued_mode": mode,
        "mode": "infra" if customer == build_state.INFRA else "customer",
        "customer": None if customer == build_state.INFRA else customer,
        "name": worker_name(state["build"], task["id"]),
        "task_file": str(brief_path),
        "billing": billing,
        "model": None,
        "effort": None,
        "worktree": None,
        "cwd": None,
    }


def launch_brief(state, task, request, base_text):
    return "\n".join(context_lines(state, task, request) + ["", *station_lines(state, task), "", "Your brief:", "",
                                                            base_text.rstrip()]) + "\n"


def resume_message(comments):
    return " ".join(["The reviewer added comments on this task since your brief. Follow them:",
                     *(f"({n}) {c['text']}" for n, c in enumerate(comments, 1))])


class Runner:
    def __init__(self, poll=DEFAULT_POLL, max_per_build=DEFAULT_MAX, max_total=DEFAULT_MAX, billing="api", key=None):
        self.key = key
        self.dir = build_state.state_dir()
        self.poll = poll
        self.max_per_build = max_per_build
        self.max_total = max_total
        self.billing = billing
        self.procs = {}
        self.seen = {}
        self.states = {}
        self.lock_handle = None
        self.settled_at = 0.0

    def acquire(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        handle = open(self.dir / LOCK, "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise RunnerBusy(f"another build runner holds {self.dir / LOCK}")
        self.lock_handle = handle

    def release(self):
        if self.lock_handle:
            fcntl.flock(self.lock_handle, fcntl.LOCK_UN)
            self.lock_handle.close()
            self.lock_handle = None

    def beat(self):
        data = {"pid": os.getpid(), "at": now_iso(), "watching": len(self.procs)}
        tmp = self.dir / f"{HEARTBEAT}.tmp"
        tmp.write_text(json.dumps(data) + "\n")
        os.replace(tmp, self.dir / HEARTBEAT)

    def builds(self):
        return sorted(path.stem for path in self.dir.glob("*.json") if build_state.ID_PATTERN.fullmatch(path.stem))

    def load(self, build):
        try:
            return build_state.read_state(build_state.build_path(build), build)
        except build_state.BuildStateError:
            return None

    def recover(self):
        for build in self.builds():
            state = self.load(build)
            for request in (state or {}).get("requests", []):
                if request["state"] != "running":
                    continue
                if request.get("pid") and pid_alive(request["pid"]):
                    self.procs[(build, request["id"])] = {"proc": None, **self.tracked(request)}
                elif request.get("pid"):
                    self.finish(build, request["id"], self.tracked(request), None)
                else:
                    build_state.update_request(build, request["id"], "failed",
                                               "the runner stopped before this request started", RUNNER)

    def tracked(self, request):
        return {"pid": request["pid"], "log": request["log"], "task": request["task"], "kind": request["kind"]}

    def refresh(self):
        builds = self.builds()
        for gone in set(self.states) - set(builds):
            self.states.pop(gone)
            self.seen.pop(gone, None)
        for build in builds:
            with contextlib.suppress(FileNotFoundError):
                mtime = build_state.build_path(build).stat().st_mtime_ns
                if self.seen.get(build) != mtime:
                    self.seen[build] = mtime
                    self.states[build] = self.load(build)

    def has_room(self, build):
        in_build = sum(1 for key in self.procs if key[0] == build)
        return len(self.procs) < self.max_total and in_build < self.max_per_build

    def tick(self):
        self.reap()
        self.refresh()
        states = [state for state in self.states.values() if state]
        for state in states:
            for request in state.get("requests", []):
                if request["state"] == "pending" and not build_state.waiting(request):
                    self.handle(state["build"], request)
        self.refresh()
        for build, request in build_state.queue_order([state for state in self.states.values() if state]):
            if self.has_room(build) and self.dependencies_done(build, request):
                self.handle(build, request)
        if time.monotonic() - self.settled_at >= SETTLE_EVERY:
            self.settled_at = time.monotonic()
            self.record_finished()
        self.beat()

    def record_finished(self):
        self.link_stations()
        for build, state in list(self.states.items()):
            for task in unwatched_running(state or {"tasks": []}):
                result = finished_result(task, probe_worker(task["launch"]["name"]))
                if not result:
                    continue
                with contextlib.suppress(build_state.BuildStateError, OSError):
                    build_state.record_result(build, task["id"], result["status"], result["line"], result["source"],
                                              expect_at=task.get("status_at"), by=RUNNER,
                                              links=station_links({**task, "result": {"line": result["line"]}}),
                                              now=now_summary(task, result, task["launch"]["name"],
                                                              datetime.datetime.now().astimezone()),
                                              run=run_of(result))

    def link_stations(self):
        records = {}
        for build, state in list(self.states.items()):
            if not state or state.get("archived"):
                continue
            for task in state["tasks"]:
                if task["status"] not in LINKABLE or task["id"] in {r["task"] for r in build_state.active_requests(state)}:
                    continue
                with contextlib.suppress(build_state.BuildStateError, OSError):
                    build_state.add_links(build, task["id"], station_links(task), RUNNER)
                    self.link_live_worker(build, state, task, records)

    def link_live_worker(self, build, state, task, records):
        if not needs_worker(task, probe_worker):
            return
        if not records:
            records.update({record["name"]: record for record in launch_records()})
        taken = {t["launch"]["name"] for t in state["tasks"] if t.get("launch") and t["id"] != task["id"]}
        for name in worker_candidates(state, task, records):
            if name not in taken and probe_worker(name)["live"]:
                build_state.link_live_worker(build, task["id"], name, RUNNER)
                return

    def dependencies_done(self, build, request):
        state = self.states.get(build)
        task = next((t for t in (state or {}).get("tasks", []) if t["id"] == request["task"]), None)
        if task is None:
            return True
        if build_state.held(task):
            return False
        if request["kind"] == "start" or request.get("mode") == "deploy":
            return build_state.is_ready(state, task)
        return build_state.after_done(state, task)

    def handle(self, build, request):
        if request["kind"] not in build_state.REQUEST_KINDS:
            build_state.update_request(build, request["id"], "failed",
                                       f"refused: {request['kind']} is not a runner action", RUNNER, expect="pending")
            return
        if build_state.needs_seal(request) and not sealed_by(self.key, build, request):
            build_state.update_request(build, request["id"], "failed",
                                       f"refused: this {request['kind']} carries no approval sealed by the running build "
                                       "app; press the button on its page again", RUNNER, expect="pending")
            return
        if not build_state.update_request(build, request["id"], "running", by=RUNNER, expect="pending"):
            return
        try:
            result = getattr(self, f"do_{request['kind']}")(build, request)
        except Refused as exc:
            build_state.update_request(build, request["id"], "failed", f"refused: {exc}", RUNNER)
            return
        except Exception as exc:
            with contextlib.suppress(build_state.BuildStateError, OSError):
                build_state.update_request(build, request["id"], "failed", f"error: {type(exc).__name__}: {exc}", RUNNER)
            return
        if result is not None:
            build_state.update_request(build, request["id"], "done", result, RUNNER)

    def task(self, build, task_id):
        state = self.load(build)
        if state is None:
            raise Refused(f"build {build} cannot be read")
        return state, build_state.find_task(state, task_id)

    def do_approve(self, build, request):
        _, task = self.task(build, request["task"])
        if not build_state.can_approve(task):
            raise Refused(f"{task['id']} is {task['status']}, not waiting for an approval")
        build_state.set_task(build, task["id"], "done", note=f"approved by {request['by']}", by=request["by"])
        return f"approved by {request['by']}"

    def do_start(self, build, request):
        if request["task"] is None:
            state = self.load(build)
            ready = [t["id"] for t in state["tasks"] if build_state.can_start(state, t)
                     and t["id"] not in {r["task"] for r in build_state.active_requests(state)}]
            if not ready:
                raise Refused("no task is ready to start")
            for task_id in ready:
                build_state.add_request(build, "start", task_id, request["by"], parent=request)
            return f"queued start for {', '.join(ready)}"
        state, task = self.task(build, request["task"])
        if not build_state.can_start(state, task):
            raise Refused(f"{task['id']} is not ready to start ({task['status']}, earlier tasks or launch record)")
        return self.spawn(build, request, task, dispatch_argv(self.briefed_launch(state, task, request)))

    def do_resume(self, build, request):
        _, task = self.task(build, request["task"])
        launch = self.launch_of(task)
        name = launch["name"]
        waiter = self.waiter_pid(name)
        if waiter and pid_alive(waiter):
            raise Refused(f"worker {name} already has a waiter (pid {waiter})")
        info = workers.backend().info(name)
        if info.get("error") or info.get("state") != "live":
            raise Refused(f"worker {name} is not live; restart it instead")
        fresh = build_state.comments_since_brief(task)
        argv = workers.backend().await_argv(name)
        if fresh:
            workers.backend().send(name, resume_message(fresh))
            build_state.mark_briefed(build, task["id"], RUNNER)
        return self.spawn(build, request, task, argv)

    def do_restart(self, build, request):
        state, task = self.task(build, request["task"])
        allowed = ("failed", "blocked", "running") if request.get("stalled") else ("failed", "blocked")
        if task["status"] not in allowed:
            raise Refused(f"{task['id']} is {task['status']}, not failed or blocked")
        launch = self.launch_of(task)
        if build_state.queued_deploy(task):
            raise Refused(f"{task['id']} is a deploy; press Queue deploy to approve a fresh deploy")
        self.retire(launch["name"])
        briefed = self.briefed_launch(state, task, request)
        return self.spawn(build, request, task, dispatch_argv(briefed, restart_cwd(launch)))

    def briefed_launch(self, state, task, request):
        launch = task["launch"]
        brief = self.dir / "briefs" / state["build"] / f"{task['id']}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        if launch.get("queued_mode") or not launch.get("task_file"):
            mode = launch.get("queued_mode") or "build"
            brief.write_text(queued_brief(state, task, {**request, "mode": mode}))
        else:
            try:
                base = pathlib.Path(launch["task_file"]).read_text()
            except OSError as exc:
                raise Refused(f"cannot read the brief {launch['task_file']}: {exc.strerror or exc}")
            brief = brief.with_name(f"{task['id']}.start.md")
            brief.write_text(launch_brief(state, task, request, base))
        build_state.mark_briefed(state["build"], task["id"], RUNNER)
        return {**launch, "task_file": str(brief)}

    def retire(self, name):
        info = workers.backend().info(name)
        if info.get("error") or info.get("state") != "live":
            return
        worker_state = workers.status_of(info).get("state")
        if worker_state not in KILLABLE:
            raise Refused(f"worker {name} is live and {worker_state or 'unknown'}; resume it instead")
        workers.backend().retire(name)

    def do_queue(self, build, request):
        state, task = self.task(build, request["task"])
        if not build_state.can_queue(state, task, stalled=bool(request.get("stalled"))):
            raise Refused(f"{task['id']} can no longer be queued ({task['status']}, launch record, customer or kind)")
        mode = build_state.queue_mode(task)
        if request.get("mode", "build") != mode:
            raise Refused(f"{task['id']} queues as {mode}, but the request asked for {request.get('mode')}")
        if mode == "deploy" and not (request.get("destination") and request.get("approved_by")):
            raise Refused(f"queue deploy of {task['id']} has no recorded destination and approval")
        brief = self.dir / "briefs" / build / f"{task['id']}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(queued_brief(state, task, request))
        if task.get("launch"):
            self.retire(task["launch"]["name"])
        launch = queued_launch(state, task, brief, self.billing, mode)
        build_state.save_launch(build, task["id"], launch, RUNNER)
        build_state.mark_briefed(build, task["id"], RUNNER)
        return self.spawn(build, request, {**task, "launch": launch}, dispatch_argv(launch))

    def launch_of(self, task):
        if not task.get("launch"):
            raise Refused(f"{task['id']} has no launch record")
        return task["launch"]

    def waiter_pid(self, name):
        return workers.backend().waiter_pid(name)

    def spawn(self, build, request, task, argv):
        log = self.dir / "logs" / build / f"{task['id']}-{request['id']}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "w") as out:
            out.write(f"$ {' '.join(argv)}\n")
            out.flush()
            proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    cwd=PACKAGE_ROOT, start_new_session=True)
        entry = {"pid": proc.pid, "log": str(log), "task": task["id"], "kind": request["kind"]}
        self.procs[(build, request["id"])] = {"proc": proc, **entry}
        build_state.update_request(build, request["id"], "running", f"{request['kind']} worker {task['launch']['name']}, log {log}",
                                   RUNNER, extra={"pid": proc.pid, "log": str(log)})
        build_state.set_task(build, task["id"], "running",
                             note=f"{request['kind']} by {request['by']}: worker {task['launch']['name']}",
                             now=f"{stamp(datetime.datetime.now().astimezone())}: {task['launch']['name']} started on {task['title']}"[:SUMMARY_LIMIT],
                             by=RUNNER)
        return None

    def reap(self):
        for key, entry in list(self.procs.items()):
            proc = entry["proc"]
            if proc is not None:
                code = proc.poll()
                if code is None:
                    continue
            elif pid_alive(entry["pid"]):
                continue
            else:
                code = None
            del self.procs[key]
            self.finish(key[0], key[1], entry, code)

    def finish(self, build, request_id, entry, code):
        line = marker_line(entry["log"])
        status = EXIT_STATUS.get(code, "failed") if code is not None else status_from_marker(line)
        note = line or (f"exit {code}" if code is not None else "the worker's waiter ended with no result line")
        outcome = "done" if status in ("done", "blocked") else "failed"
        detail = f"exit {code}" if code is not None else "waiter ended"
        try:
            task = next(t for t in build_state.read_state(build_state.build_path(build), build)["tasks"] if t["id"] == entry["task"])
            found = {"line": note, "status": status, "now": None}
            build_state.set_task(build, entry["task"], status, note=note,
                                 now=now_summary(task, found, (task.get("launch") or {}).get("name") or "the worker",
                                                 datetime.datetime.now().astimezone()), by=RUNNER)
            build_state.update_request(build, request_id, outcome, f"{detail}, task {status}: {note}", RUNNER)
        except (build_state.BuildStateError, OSError) as exc:
            print(f"runner: could not record {build} {request_id} ({status}: {note}): {exc}", file=sys.stderr, flush=True)

    def run(self, once=False, stop=None):
        self.acquire()
        try:
            self.recover()
            while True:
                try:
                    self.tick()
                except Exception as exc:
                    print(f"runner: pass failed, retrying: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                if once or (stop is not None and stop.is_set()):
                    return
                time.sleep(self.poll)
        finally:
            self.release()


def add_runner_args(ap):
    ap.add_argument("--poll", type=float, default=DEFAULT_POLL, help="seconds between passes (default 2)")
    ap.add_argument("--max-per-build", type=int, default=DEFAULT_MAX, help="workers at once in one build (default 2)")
    ap.add_argument("--max-total", type=int, default=DEFAULT_MAX, help="workers at once across builds (default 2)")
    ap.add_argument("--billing", choices=build_state.BILLINGS, default="api", help="billing for queued tasks (default api)")


def runner_from(args, key=None):
    return Runner(args.poll, args.max_per_build, args.max_total, args.billing, key)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Act on requests written to build files in $BUILD_STATE_DIR.")
    ap.add_argument("--once", action="store_true", help="one pass, then wait for the workers it started")
    add_runner_args(ap)
    args = ap.parse_args(argv)
    runner = runner_from(args)
    try:
        runner.run(once=args.once)
    except RunnerBusy as exc:
        print(f"failed: {exc} - recover: stop the other runner, or leave it running", flush=True)
        return 1
    except KeyboardInterrupt:
        return 0
    if args.once:
        while runner.procs:
            time.sleep(0.2)
            runner.reap()
    return 0


if __name__ == "__main__":
    sys.exit(main())
