#!/usr/bin/env python3
import argparse
import datetime
import fnmatch
import getpass
import hmac
import http.server
import json
import mimetypes
import os
import pathlib
import re
import secrets
import sys
import threading
import urllib.parse

from . import runner as build_runner
from . import state as build_state
from . import workers

HERE = pathlib.Path(__file__).resolve().parent
PAGE = HERE / "app.html"
DEFAULT_PORT = 8765
LOCAL_PREFIX = "/local/"
LOCAL_MAX_BYTES = 50_000_000
LOCAL_DIRS_ENV = "BUILD_CONTROL_LOCAL_DIRS"
LOCAL_DENIED_NAMES = ("*.settings.json", "*token*", "*secret*", "*credential*", "*.pem", "*.key")
RUNNER_FRESH_SECONDS = 15
BY = os.environ.get("BUILD_APP_USER") or getpass.getuser()
MAX_BODY = 262_144
NAME_LIMIT = 120
GOAL_LIMIT = 2_000
TASK_LIMIT = 200
MAX_NEW_TASKS = 40
DEFAULT_PHASE = ("tasks", "Tasks")
GENERIC_LABEL = "Generic key"
COMMENT_LIMIT = build_state.COMMENT_LIMIT
DESCRIPTION_LIMIT = build_state.DESCRIPTION_LIMIT
PROBE_MESSAGE_LIMIT = build_runner.PROBE_MESSAGE_LIMIT
probe_message = build_runner.probe_message
ACTIVITY = {"working": "working", "idle": "idle", "done": "finished", "blocked": "waiting for input", "error": "blocked"}
STUCK_ACTIONS = ("approve", "resume", "restart")
READY_ACTIONS = ("queue", "start")


def probe_worker(name, fresh=False):
    return build_runner.probe_worker(name, fresh)


def token_path():
    override = os.environ.get("BUILD_APP_TOKEN_FILE")
    return pathlib.Path(override).expanduser() if override else workers.home() / "token"


def load_token(rotate=False):
    path = token_path()
    if not rotate:
        try:
            existing = path.read_text().strip()
        except OSError:
            existing = ""
        if existing:
            path.chmod(0o600)
            return existing
    token = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".tmp"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(token + "\n")
    os.replace(path.with_name(path.name + ".tmp"), path)
    return token


def activity(found):
    if not found["live"]:
        return "exited"
    return ACTIVITY.get(found["state"], "working")


def finished_reason(task, found, watched):
    if task["id"] in watched:
        return None
    if found["live"] and found["state"] == "done":
        return ("finished, recording its result line" if found.get("marker")
                else "finished with no result line on its screen")
    if not found["live"] and build_runner.finished_result(task, found):
        return "exited, recording its result line"
    return None


def worker_health(state):
    watched = {r["task"] for r in build_state.active_requests(state)}
    health = {}
    for task in state["tasks"]:
        if task["status"] != "running":
            continue
        since = task.get("status_at") or task["updated_at"]
        launch = task.get("launch")
        if not launch:
            health[task["id"]] = {"stalled": True, "linked": False, "live": None, "worker": None, "state": None, "msg": "",
                                  "reason": "no worker is linked and none was found running for it",
                                  "activity": "no worker", "since": since,
                                  "line": "No live worker is linked to this station."}
            continue
        found = probe_worker(launch["name"])
        row = {"worker": launch["name"], "linked": True, "live": found["live"], "state": found["state"], "msg": found["msg"],
               "stalled": False, "reason": "", "activity": activity(found), "since": since,
               "line": found.get("line") or found["msg"]}
        finished = finished_reason(task, found, watched)
        if finished:
            row.update(stalled=True, reason=finished)
        elif not found["live"]:
            row.update(stalled=True, reason=f"exited: {found['msg']}")
        elif found["state"] == "blocked":
            row.update(stalled=True, reason=f"waiting for input: {found['msg'] or 'a prompt on its screen'}")
        elif found["state"] == "error":
            row.update(stalled=True, reason=f"blocked: {found['msg'] or 'the worker reported an error'}")
        health[task["id"]] = row
    return health


def slot_count(health_by_build, limits):
    rows = [row for health in health_by_build.values() for row in health.values()]
    stalled = sum(1 for row in rows if row["stalled"])
    return {"running": len(rows) - stalled, "stalled": stalled, "slots": limits["total"]}


GROUP_ORDER = ("needs-you", "stalled", "failed", "blocked", "held", "ready", "queued", "running", "earlier")


def group_label(root, hold=None):
    title, kind = root["title"], root["state"]
    if kind == "held":
        return build_state.hold_heading(hold)
    return {"running": f"Waiting on {title} (running)", "queued": f"Waiting on {title} (queued)",
            "needs-you": f"Waiting on you: {title}", "stalled": f"Waiting on {title}, stalled",
            "failed": f"Waiting on {title}, failed", "blocked": f"Waiting on {title}, blocked",
            "ready": f"Waiting on {title} to be started"}.get(kind, "Waiting on earlier stations")


def waiting_row(state, task, found):
    head = (build_state.station_item(state, task) if found["state"] == "held"
            else found["root"] or {"task": task["id"], "title": "earlier stations", "state": "earlier", "word": ""})
    return {"build": state["build"], "project": state["title"], "task": task["id"], "title": task["title"],
            "reason": found["line"], "why": found["why"], "unblock": found["unblock"],
            "root": {key: head[key] for key in ("task", "title", "state", "word")},
            "hold": task.get("hold") if found["state"] == "held" else None}


def waiting_groups(rows, titles):
    groups = {}
    for row in rows:
        key = (row["build"], row["root"]["task"])
        group = groups.get(key)
        if group is None:
            root = row["root"]
            group = groups[key] = {"build": row["build"], "project": titles[row["build"]], "task": root["task"],
                                   "title": root["title"], "state": root["state"], "word": root["word"],
                                   "label": group_label(root, row["hold"]), "action": root["state"] not in build_state.MOVING,
                                   "reason": "", "items": []}
        if row["hold"] and row["task"] == group["task"]:
            group["reason"] = row["hold"]["reason"]
            continue
        group["items"].append({key: row[key] for key in ("build", "project", "task", "title", "reason", "why", "unblock")})
    return sorted(groups.values(), key=lambda g: (GROUP_ORDER.index(g["state"]) if g["state"] in GROUP_ORDER else len(GROUP_ORDER),
                                                  -len(g["items"])))


def lanes_for(state, health, order, actions):
    build, title = state["build"], state["title"]
    ranks = {r["task"]: rank for rank, (b, r) in enumerate(order, 1) if b == build}
    explained = build_state.explain_all(state, stalled_of(health), ranks)
    base = lambda t: {"build": build, "project": title, "task": t["id"], "title": t["title"]}
    queued = {r["task"]: rank for rank, (b, r) in enumerate(order, 1) if b == build}
    running, stuck, ready, waiting = [], [], [], []
    for task in build_state.ordered_tasks(state):
        row = health.get(task["id"])
        task_actions = actions["tasks"].get(task["id"], [])
        if task["status"] == "running" and row and not row["stalled"]:
            running.append({**base(task), "worker": row["worker"], "since": row["since"], "activity": row["activity"],
                            "line": row["line"]})
        elif (row and row["stalled"]) or task["status"] in build_state.STUCK:
            reason = row["reason"] if row else (task.get("note") or task["status"])
            stuck.append({**base(task), "status": task["status"], "reason": reason, "since": task.get("status_at"),
                          "actions": [a for a in task_actions if a in STUCK_ACTIONS], "links": task.get("links", []),
                          "can_resume": True})
        elif task["id"] in queued:
            continue
        elif task.get("kind") == "decide" and task["status"] == "not-started" and build_state.after_done(state, task):
            stuck.append({**base(task), "status": "needs-you", "reason": "your decision", "since": task.get("status_at"),
                          "actions": ["approve"], "links": task.get("links", []), "can_resume": False})
        elif task["status"] == "not-started" and any(a in READY_ACTIONS for a in task_actions):
            ready.append({**base(task), "action": next(a for a in task_actions if a in READY_ACTIONS)})
        elif task["status"] == "not-started" and explained.get(task["id"], {}).get("state") in ("waiting", "held"):
            waiting.append(waiting_row(state, task, explained[task["id"]]))
    return {"running": running, "stuck": stuck, "ready": ready, "waiting": waiting}


def queue_rows(states, order, only=None):
    titles = {s["build"]: s["title"] for s in states}
    tasks = {(s["build"], t["id"]): t for s in states for t in s["tasks"]}
    return [{"rank": rank, "build": build, "project": titles[build], "request": r["id"], "task": r["task"],
             "title": tasks[(build, r["task"])]["title"] if (build, r["task"]) in tasks else r["task"],
             "kind": r["kind"], "mode": r.get("mode"), "destination": r.get("destination"), "at": r["at"]}
            for rank, (build, r) in enumerate(order, 1) if only in (None, build)]


def now_next(states, healths, order, only=None):
    lanes = {"running": [], "stuck": [], "queue": queue_rows(states, order, only), "ready": [], "waiting": []}
    for state in states:
        if state.get("archived") or only not in (None, state["build"]):
            continue
        health = healths[state["build"]]
        found = lanes_for(state, health, order, build_state.available_actions(state, stalled_of(health)))
        for key, rows in found.items():
            lanes[key] += rows
    lanes["waiting"] = waiting_groups(lanes["waiting"], {s["build"]: s["title"] for s in states})
    return lanes


def stalled_of(health):
    return {task_id: {"reason": row["reason"], "live": row["live"]} for task_id, row in health.items() if row["stalled"]}


def runner_status():
    path = build_state.state_dir() / build_runner.HEARTBEAT
    try:
        beat = json.loads(path.read_text())
        at = datetime.datetime.fromisoformat(beat["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"live": False}
    age = (datetime.datetime.now().astimezone() - at).total_seconds()
    return {"live": age < RUNNER_FRESH_SECONDS, "at": beat["at"], "watching": beat.get("watching", 0)}


def all_states():
    states = []
    for path in sorted(build_state.state_dir().glob("*.json")):
        if not build_state.ID_PATTERN.fullmatch(path.stem):
            continue
        try:
            states.append(build_state.read_state(path, path.stem))
        except build_state.BuildStateError:
            continue
    return states


def builds_summary():
    rows = []
    for state in all_states():
        counts = {}
        for task in state["tasks"]:
            counts[task["status"]] = counts.get(task["status"], 0) + 1
        rows.append({"build": state["build"], "title": state["title"], "revision": state["revision"],
                     "updated_at": state["updated_at"], "customer": state.get("customer"), "counts": counts})
    return {"builds": rows, "runner": runner_status()}


def live_healths(states):
    return {s["build"]: worker_health(s) if not s.get("archived") else {} for s in states}


def build_view(name, limits=None):
    limits = limits or default_limits()
    path = build_state.build_path(name)
    state = build_state.read_state(path, name)
    states = [s for s in all_states() if s["build"] != name] + [state]
    order = build_state.queue_order(states)
    queued = {request["task"]: rank for rank, (build, request) in enumerate(order, 1) if build == name}
    modes = {task["id"]: build_state.queue_mode(task) for task in state["tasks"]}
    healths = live_healths(states)
    health = healths[name] = worker_health(state)
    return {"state": state, "actions": build_state.available_actions(state, stalled_of(health)), "queued": queued,
            "explain": build_state.explain_all(state, stalled_of(health), queued),
            "architecture": build_state.architecture_view(state), "line": build_state.line_view(state, stalled_of(health), queued),
            "checks": build_state.check_build(state, stalled_of(health), queued, workers=app_workers(health)),
            "modes": modes, "workers": health, "status": project_status(state), "runner": runner_status(),
            "limits": limits, "slots": slot_count(healths, limits), "lanes": now_next(states, healths, order, name)}


_launch_cache = {"at": None, "records": []}
_launch_lock = threading.Lock()
LAUNCH_CACHE_SECONDS = 60


def cached_launch_records():
    with _launch_lock:
        stamp = _launch_cache["at"]
        if stamp is None or datetime.datetime.now() - stamp > datetime.timedelta(seconds=LAUNCH_CACHE_SECONDS):
            try:
                records = [r for r in workers.backend().launch_records() if isinstance(r, dict)]
            except (OSError, workers.Refused):
                records = []
            _launch_cache.update(at=datetime.datetime.now(), records=records)
        return _launch_cache["records"]


def app_workers(health):
    return {"live": {row["worker"] for row in health.values() if row.get("live") and row.get("worker")},
            "launches": cached_launch_records()}


def default_limits():
    return {"per_build": build_runner.DEFAULT_MAX, "total": build_runner.DEFAULT_MAX}


def clients_path():
    override = os.environ.get("BUILD_CONTROL_CLIENTS")
    return pathlib.Path(override).expanduser() if override else workers.home() / "clients.json"


def routed_customers():
    try:
        clients = json.loads(clients_path().read_text())["clients"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [{"key": c["key"], "label": c.get("label") or c["key"], "routed": True}
            for c in clients if isinstance(c, dict) and isinstance(c.get("key"), str)]


def customer_list(states):
    customers = routed_customers()
    known = {c["key"] for c in customers}
    customers.append({"key": build_state.INFRA, "label": "Infrastructure", "routed": True})
    known.add(build_state.INFRA)
    for key in sorted({s.get("customer") for s in states if s.get("customer")} - known):
        customers.append({"key": key, "label": key, "routed": False})
    return customers


def project_status(state):
    statuses = [task["status"] for task in state["tasks"]]
    if state.get("archived"):
        return "archived"
    if "needs-you" in statuses:
        return "needs-you"
    if "running" in statuses or any(r["state"] == "running" for r in state.get("requests", [])):
        return "running"
    if any(status in ("failed", "blocked") for status in statuses):
        return "blocked"
    if statuses and all(status in build_state.FINISHED for status in statuses):
        return "done"
    return "planned"


def project_row(state):
    counts = {}
    for task in state["tasks"]:
        counts[task["status"]] = counts.get(task["status"], 0) + 1
    return {"build": state["build"], "title": state["title"], "customer": state.get("customer"),
            "goal": state.get("goal", ""), "now": state.get("now", ""), "archived": bool(state.get("archived")),
            "status": project_status(state), "updated_at": state["updated_at"], "revision": state["revision"],
            "counts": counts, "done": sum(counts.get(s, 0) for s in build_state.FINISHED),
            "needs_you": counts.get("needs-you", 0), "total": len(state["tasks"])}


def workspace_view(limits=None):
    limits = limits or default_limits()
    states = all_states()
    live = [s for s in states if not s.get("archived")]
    order = build_state.queue_order(states)
    healths = live_healths(states)
    lanes = now_next(states, healths, order)
    running = lanes["running"]
    queue = lanes["queue"]
    approvals = [{"build": s["build"], "project": s["title"], "task": t["id"], "title": t["title"],
                  "note": t.get("note", ""), "since": t.get("status_at") or t["updated_at"]}
                 for s in live for t in s["tasks"] if t["status"] == "needs-you"]
    return {"projects": [project_row(s) for s in states], "customers": customer_list(states), "running": running,
            "queue": queue, "approvals": approvals, "trash": build_state.list_trash(), "limits": limits,
            "slots": slot_count(healths, limits), "lanes": lanes, "runner": runner_status()}


def text_field(data, key, limit, required=False):
    value = data.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise ApiError(400, f"{key} is required")
    value = value.strip()
    if len(value) > limit:
        raise ApiError(400, f"{key} is longer than {limit} characters")
    return value


def checked_customer_key(value):
    if not value:
        raise ApiError(400, "customer is required: pick a customer key or type a generic key")
    if value != build_state.INFRA and not build_state.CUSTOMER_KEY_PATTERN.fullmatch(value):
        raise ApiError(400, f"bad customer key {value!r}: use letters, digits, - and _")
    return value


def new_task_titles(data):
    tasks = data.get("tasks") or []
    if not isinstance(tasks, list) or any(not isinstance(t, str) for t in tasks):
        raise ApiError(400, "tasks must be a list of titles")
    titles = [t.strip() for t in tasks if t.strip()]
    if len(titles) > MAX_NEW_TASKS:
        raise ApiError(400, f"add at most {MAX_NEW_TASKS} tasks at once")
    if any(len(t) > TASK_LIMIT for t in titles):
        raise ApiError(400, f"a task title is longer than {TASK_LIMIT} characters")
    return titles


def free_build_id(title):
    base = build_state.slug(title, "project")
    candidate, number = base, 2
    while build_state.build_path(candidate).exists():
        candidate = f"{base[:build_state.SLUG_LENGTH - len(str(number)) - 1]}-{number}"
        number += 1
    return candidate


def create_project(data):
    title = text_field(data, "name", NAME_LIMIT, required=True)
    customer = checked_customer_key(text_field(data, "customer", 64, required=True))
    goal = text_field(data, "goal", GOAL_LIMIT) or ""
    titles = new_task_titles(data)
    for _ in range(5):
        build = free_build_id(title)
        try:
            build_state.create_build(build, title, customer, goal, by=BY)
            break
        except build_state.BuildStateError:
            if not build_state.build_path(build).exists():
                raise
    else:
        raise ApiError(409, f"could not pick a free id for {title!r}; try another name")
    for task_title in titles:
        build_state.add_task(build, task_title, DEFAULT_PHASE[0], phase_title=DEFAULT_PHASE[1], by=BY)
    return {"ok": f"created {title}", "build": build}


def edit_project(data):
    build = text_field(data, "build", 64, required=True)
    changes = {"title": text_field(data, "name", NAME_LIMIT), "goal": text_field(data, "goal", GOAL_LIMIT),
               "now": text_field(data, "now", GOAL_LIMIT), "plan": text_field(data, "plan", GOAL_LIMIT)}
    customer = text_field(data, "customer", 64)
    if customer is not None:
        changes["customer"] = checked_customer_key(customer)
    if changes["title"] == "":
        raise ApiError(400, "name cannot be empty")
    message = build_state.update_meta(build, changes, BY)
    return {"ok": message, "build": build}


def archive_project(data):
    build = text_field(data, "build", 64, required=True)
    archived = data.get("archived", True)
    if not isinstance(archived, bool):
        raise ApiError(400, "archived must be true or false")
    return {"ok": build_state.set_archived(build, archived, BY), "build": build}


def id_list(data, key):
    value = data.get(key) or []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ApiError(400, f"{key} must be a list of ids")
    return value


def fail_field(data):
    fail = data.get("fail")
    if fail is None:
        return None
    if not isinstance(fail, dict):
        raise ApiError(400, "fail must be an object with label and next")
    return {"label": fail.get("label") if isinstance(fail.get("label"), str) else "",
            "next": fail.get("next") if isinstance(fail.get("next"), str) else build_state.FAIL_END}


def phase_fields(data):
    phase_title = text_field(data, "phase_title", NAME_LIMIT)
    phase = text_field(data, "phase", 64)
    if not phase and phase_title:
        phase = build_state.slug(phase_title, "phase")
    return phase, phase_title


def add_project_task(data):
    build = text_field(data, "build", 64, required=True)
    title = text_field(data, "title", TASK_LIMIT, required=True)
    phase, phase_title = phase_fields(data)
    phase = phase or DEFAULT_PHASE[0]
    phase_title = phase_title or (DEFAULT_PHASE[1] if phase == DEFAULT_PHASE[0] else phase)
    kind = text_field(data, "kind", 32) or None
    destination = text_field(data, "destination", TASK_LIMIT) or None
    description = text_field(data, "description", DESCRIPTION_LIMIT) or None
    message, task = build_state.add_task(build, title, phase, phase_title=phase_title, kind=kind,
                                         destination=destination, after=id_list(data, "after"), by=BY,
                                         description=description, fail=fail_field(data), strict=True,
                                         parts=id_list(data, "parts"))
    return {"ok": message, "task": task}


def edit_project_task(data):
    build = text_field(data, "build", 64, required=True)
    task_id = text_field(data, "task", 64, required=True)
    changes = {}
    for key, limit in (("title", TASK_LIMIT), ("description", DESCRIPTION_LIMIT), ("kind", 32),
                       ("destination", TASK_LIMIT)):
        if key in data:
            changes[key] = text_field(data, key, limit) or ""
    if "after" in data:
        changes["after"] = id_list(data, "after")
    if "parts" in data:
        changes["parts"] = id_list(data, "parts")
    if "fail" in data:
        changes["fail"] = fail_field(data)
    phase, phase_title = phase_fields(data)
    if phase:
        changes["phase"] = phase
        if phase_title:
            changes["phase_title"] = phase_title
    return {"ok": build_state.edit_task(build, task_id, changes, BY), "build": build, "task": task_id}


def delete_project_task(data):
    build = text_field(data, "build", 64, required=True)
    task_id = text_field(data, "task", 64, required=True)
    message, entry = build_state.delete_task(build, task_id, BY)
    return {"ok": message, "trash": entry}


def set_project_architecture(data):
    build = text_field(data, "build", NAME_LIMIT, required=True)
    if data.get("architecture") is None:
        return {"ok": build_state.clear_architecture(build, BY)}
    return {"ok": build_state.set_architecture(build, data["architecture"], BY)}


def delete_project(data):
    build = text_field(data, "build", 64, required=True)
    message, entry = build_state.delete_build(build, BY)
    return {"ok": message, "trash": entry}


def restore_entry(data):
    entry = text_field(data, "entry", 200, required=True)
    return {"ok": build_state.restore_trash(entry, BY)}


def comment_task(data):
    build = text_field(data, "build", 64, required=True)
    task_id = text_field(data, "task", 64, required=True)
    text = text_field(data, "text", COMMENT_LIMIT, required=True)
    message, comment = build_state.add_comment(build, task_id, text, BY)
    return {"ok": message, "comment": comment}


def build_stalled(build):
    return stalled_of(worker_health(build_state.read_state(build_state.build_path(build), build)))


def attach_task(data):
    build = text_field(data, "build", 64, required=True)
    task_id = text_field(data, "task", 64, required=True)
    worker = text_field(data, "worker", 32, required=True)
    if not build_state.WORKER_NAME_PATTERN.fullmatch(worker):
        raise ApiError(400, f"bad worker name {worker!r}: use 1 to 32 of a-z 0-9 - _")
    found = probe_worker(worker, fresh=True)
    if not found["live"]:
        raise ApiError(409, f"worker {worker} is not live ({found['msg']}); check the worker name")
    message = build_state.attach_worker(build, task_id, worker, BY, build_stalled(build))
    _, request = build_state.add_request(build, "resume", task_id, BY)
    return {"ok": message, "request": request}


def fresh_worker_name(build, task):
    previous = (task.get("launch") or {}).get("name")
    if not previous:
        return build_runner.worker_name(build, task["id"])
    base = re.sub(r"-r\d+$", "", previous)
    known = {record["name"] for record in build_runner.launch_records()}
    for attempt in range(2, 100):
        suffix = f"-r{attempt}"
        name = f"{base[:32 - len(suffix)].rstrip('-_')}{suffix}"
        if name not in known and not probe_worker(name)["live"]:
            return name
    raise ApiError(409, f"no free worker name for {previous}")


def resume_prompt(state, task):
    launch = task.get("launch") or {}
    name = fresh_worker_name(state["build"], task)
    customer = state.get("customer") or launch.get("customer") or "infra"
    target = "--infra" if launch.get("mode") == "infra" or customer == build_state.INFRA else customer
    brief = launch.get("task_file") or str(build_state.state_dir() / "briefs" / f"{name}.brief.md")
    result = (task.get("result") or {}).get("line") or task.get("note") or "nothing recorded"
    asks = [part.strip() for part in re.split(r"(?i)\b(?:needs input|needs approval):", result)[1:] if part.strip()]
    links = task.get("links", [])
    lines = [f"Resume a build station with a fresh worker. Station: {task['title']} ({task['id']}), status {task['status']}.",
             f"Project: {state['title']} ({state['build']}), customer {customer}.",
             f"Goal: {state.get('goal') or task.get('description') or 'not recorded'}"]
    if task.get("description") and state.get("goal"):
        lines.append(f"What the station does: {task['description']}")
    lines.append(f"Last result: {result}")
    lines.append("Links: " + ("; ".join(f"{link['label']} {link['url']}" for link in links) if links else "none recorded"))
    lines.append("Open questions: " + (" | ".join(asks) if asks else "none recorded beyond the last result"))
    lines.append(f"Previous worker: {launch.get('name') or 'none linked'}" + (f" (cwd {launch['cwd']})" if launch.get("cwd") else ""))
    lines.append(f"Brief: {launch.get('task_file') or 'none yet; write one at ' + brief + ' from the station above'}")
    lines.append(f"Restart it with a fresh worker named {name} for {target}, using the brief above.")
    return {"prompt": "\n".join(lines), "worker": name}


def resume_prompt_for(build, task_id):
    state = build_state.read_state(build_state.build_path(build), build)
    return resume_prompt(state, build_state.find_task(state, task_id))


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "build-app"
    token = ""
    key = b""
    port = DEFAULT_PORT
    limits = None

    def log_message(self, fmt, *args):
        return

    def allowed_hosts(self):
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def check_host(self):
        if self.headers.get("Host") not in self.allowed_hosts():
            raise ApiError(403, "wrong host")
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{host}" for host in self.allowed_hosts()}:
            raise ApiError(403, "wrong origin")

    def check_token(self):
        if not hmac.compare_digest(self.headers.get("X-Build-Token", ""), self.token):
            raise ApiError(401, "missing or wrong token: open the URL printed at launch or in the token file")

    def send(self, status, body, kind="application/json", local=False):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        if local:
            self.send_header("Content-Security-Policy", "sandbox allow-scripts; default-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
        else:
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def respond(self, action):
        try:
            self.check_host()
            self.send(200, action())
        except ApiError as exc:
            self.send(exc.status, {"error": exc.message})
        except build_state.BuildStateError as exc:
            self.send(400, {"error": str(exc)})

    def local_token(self):
        return hmac.new(self.key, b"local-files-v1", "sha256").hexdigest()

    def get_local(self, rest):
        try:
            if self.headers.get("Host") not in self.allowed_hosts():
                raise ApiError(403, "wrong host")
            sent_token, _, quoted_path = rest.partition("/")
            if not hmac.compare_digest(urllib.parse.unquote(sent_token), self.local_token()):
                raise ApiError(401, "missing or wrong token")
            target = resolve_local("/" + urllib.parse.unquote(quoted_path))
            data = target.read_bytes()
        except ApiError as exc:
            self.send(exc.status, {"error": exc.message})
            return
        except OSError:
            self.send(404, {"error": "no such file"})
            return
        self.send(200, data, local_content_type(target), local=True)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path.startswith(LOCAL_PREFIX):
            self.get_local(url.path[len(LOCAL_PREFIX):])
            return
        if url.path == "/":
            try:
                self.check_host()
            except ApiError as exc:
                self.send(exc.status, {"error": exc.message})
                return
            self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            return
        query = urllib.parse.parse_qs(url.query)
        routes = {
            "/api/builds": lambda: builds_summary(),
            "/api/build": lambda: build_view((query.get("name") or [""])[0], self.limits),
            "/api/workspace": lambda: workspace_view(self.limits),
            "/api/local-token": lambda: {"token": self.local_token()},
            "/api/trash": lambda: {"trash": build_state.list_trash()},
            "/api/resume-prompt": lambda: resume_prompt_for((query.get("build") or [""])[0], (query.get("task") or [""])[0]),
        }
        route = routes.get(url.path)
        if route is None:
            self.send(404, {"error": "not found"})
            return
        self.respond(lambda: (self.check_token(), route())[1])

    def body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad Content-Length")
        if length < 0:
            raise ApiError(400, "bad Content-Length")
        if length > MAX_BODY:
            raise ApiError(413, "request too large")
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ApiError(415, "send application/json")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            raise ApiError(400, "body is not JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "body must be a JSON object")
        return data

    def do_POST(self):
        routes = {"/api/request": self.post_request, "/api/cancel": self.post_cancel,
                  "/api/project/create": create_project, "/api/project/edit": edit_project,
                  "/api/project/archive": archive_project,
                  "/api/project/architecture": set_project_architecture, "/api/project/delete": delete_project,
                  "/api/task/add": add_project_task, "/api/task/edit": edit_project_task,
                  "/api/task/delete": delete_project_task, "/api/task/comment": comment_task,
                  "/api/task/attach": attach_task, "/api/trash/restore": restore_entry}
        route = routes.get(urllib.parse.urlsplit(self.path).path)
        if route is None:
            self.send(404, {"error": "not found"})
            return
        self.respond(lambda: (self.check_token(), route(self.body()))[1])

    def post_request(self, data):
        text = {key: data.get(key) if isinstance(data.get(key), str) else None
                for key in ("build", "kind", "task", "comment", "mode", "destination")}
        if not text["build"] or not text["kind"]:
            raise ApiError(400, "build and kind are required")
        key = self.key
        stalled = build_stalled(text["build"]) if text["task"] else {}
        message, request = build_state.add_request(text["build"], text["kind"], text["task"] or None, BY,
                                                   text["comment"], text["mode"], text["destination"],
                                                   sealer=lambda build, req: build_runner.seal(key, build, req),
                                                   stalled=stalled)
        return {"ok": message, "request": request}

    def post_cancel(self, data):
        build, request_id = data.get("build"), data.get("request")
        if not isinstance(build, str) or not isinstance(request_id, str):
            raise ApiError(400, "build and request are required")
        request = build_state.cancel_request(build, request_id, BY)
        if request is None:
            raise ApiError(409, f"request {request_id} started before it could be cancelled")
        return {"ok": f"request {request_id} cancelled", "request": request}


def local_roots():
    configured = os.environ.get(LOCAL_DIRS_ENV)
    dirs = configured.split(os.pathsep) if configured else [str(build_state.state_dir()), os.getcwd()]
    return [pathlib.Path(os.path.realpath(os.path.expanduser(d))) for d in dirs if d]


def resolve_local(raw_path):
    if "\0" in raw_path or not raw_path.startswith("/"):
        raise ApiError(400, "not an absolute path")
    target = pathlib.Path(os.path.realpath(raw_path))
    for root in local_roots():
        if target == root or root not in target.parents:
            continue
        parts = target.relative_to(root).parts
        if any(part.startswith(".") for part in parts):
            raise ApiError(403, "hidden files are not served")
        if any(fnmatch.fnmatch(parts[-1].lower(), pattern) for pattern in LOCAL_DENIED_NAMES):
            raise ApiError(403, "this file name is not served")
        if not target.is_file():
            raise ApiError(404, "no such file")
        if target.stat().st_size > LOCAL_MAX_BYTES:
            raise ApiError(413, "file too large")
        return target
    raise ApiError(403, "outside the folders this app serves")


def local_content_type(path):
    guessed = mimetypes.guess_type(path.name)[0] or "text/plain"
    if guessed.startswith("text/") and "charset" not in guessed:
        guessed += "; charset=utf-8"
    return guessed


def make_server(port, token, key, limits=None):
    handler = type("BoundHandler", (Handler,), {"token": token, "key": key, "port": port,
                                                "limits": limits or default_limits()})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    handler.port = server.server_address[1]
    return server


def start_runner(args, stop, key):
    runner = build_runner.runner_from(args, key)
    try:
        runner.acquire()
    except build_runner.RunnerBusy as exc:
        print(f"runner: not started here, {exc}", flush=True)
        return None
    runner.release()

    def loop():
        try:
            runner.run(stop=stop)
        except build_runner.RunnerBusy as exc:
            print(f"runner: stopped, {exc}", flush=True)

    thread = threading.Thread(target=loop, name="build-runner", daemon=True)
    thread.start()
    return thread


def main(argv=None):
    ap = argparse.ArgumentParser(prog="build_control serve", description="Local build control page and its runner.")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--rotate-token", action="store_true", help="replace the stored token with a new one")
    ap.add_argument("--no-runner", action="store_true", help="serve the page only")
    build_runner.add_runner_args(ap)
    args = ap.parse_args(argv)
    token = load_token(rotate=args.rotate_token)
    key = secrets.token_bytes(32)
    try:
        server = make_server(args.port, token, key, {"per_build": args.max_per_build, "total": args.max_total})
    except OSError as exc:
        print(f"failed: cannot listen on 127.0.0.1:{args.port}: {exc.strerror} - recover: pass --port <free port>", flush=True)
        return 1
    stop = threading.Event()
    if not args.no_runner:
        start_runner(args, stop, key)
    port = server.server_address[1]
    print(f"builds: {build_state.state_dir()}", flush=True)
    print(f"url: http://127.0.0.1:{port}/#token={token}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
