#!/usr/bin/env python3
import argparse
import contextlib
import copy
import datetime
import fcntl
import json
import os
import pathlib
import re
import sys
import tempfile

from . import workers

SCHEMA = "build-state/2"
STATUSES = ("not-started", "running", "done", "failed", "blocked", "needs-you", "skipped")
ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
FILE_MODE = 0o644
TOP_LEVEL = {"build": str, "title": str, "revision": int, "updated_at": str, "phases": list, "tasks": list,
             "history": list}
TASK_KEYS = ("id", "phase", "title", "status", "updated_at", "updated_by")
REQUEST_KEYS = ("id", "kind", "by", "at", "state")
REQUEST_KINDS = ("approve", "start", "resume", "restart", "queue")
REQUEST_STATES = ("pending", "running", "done", "failed", "cancelled")
QUEUED_KINDS = ("start", "queue")
DEPLOY_KINDS = ("deploy", "promote", "release", "rollout")
NEVER_QUEUE_KINDS = ("message", "decide", "delete")
DEPLOY_WORDS = re.compile(r"\b(deploy\w*|promot\w*|release\w*|roll[\s-]?out\w*|go[\s-]live|production)\b", re.I)
NEVER_QUEUE_WORDS = re.compile(r"\b(messag\w*|email\w*|notify\w*|delet\w*|drop\w*|purg\w*)\b", re.I)
QUEUE_MODES = ("build", "deploy")
INFRA = "infra"
ACTIVE_REQUEST_STATES = ("pending", "running")
FINISHED = ("done", "skipped")
BILLINGS = ("api", "sub")
WORKER_NAME_PATTERN = re.compile(r"[a-z0-9_-]{1,32}")
CUSTOMER_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
COLUMNS = ("planned", "queued", "running", "built", "deployed", "blocked")
STUCK = ("blocked", "failed", "needs-you")
META_KEYS = ("title", "customer", "goal", "plan", "now")
SLUG_LENGTH = 48
FAIL_END = "end"
TRASH = "trash"
TRASH_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}(~[a-z0-9][a-z0-9-]{0,63})?~\d{8}T\d{12}")
EDITABLE = ("title", "description", "after", "phase", "phase_title", "fail", "kind", "destination", "parts")
DESCRIPTION_LIMIT = 4_000
COMMENT_LIMIT = 4_000
FAIL_LIMIT = 200
LINK_LIMIT = 8
HOLD_LIMIT = 300
RESOURCE_LIMIT = 80
MOVING = ("running", "queued")
ROOT_ORDER = ("stalled", "needs-you", "failed", "blocked", "held", "ready", "queued", "running")
URL_RE = re.compile(r"https?://[^\s<>\"'│)\]]+")
PR_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/(\d+)")
LOCAL_HTML_RE = re.compile(r"(?<![\w/.])((?:~|/(?:Users|home)/[\w.-]+)/[^\s<>\"'│]*\.html)(?![\w/])")


class BuildStateError(Exception):
    pass


def state_dir():
    override = os.environ.get("BUILD_STATE_DIR")
    return pathlib.Path(override).expanduser() if override else workers.home() / "builds"


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def default_by():
    return os.environ.get("BUILD_STATE_BY") or "unknown"


def checked_id(kind, value):
    if not ID_PATTERN.fullmatch(value):
        raise BuildStateError(f"bad {kind} id {value!r}: use 1 to 64 of a-z 0-9 -, starting with a letter or digit")
    return value


def checked_status(value):
    if value not in STATUSES:
        raise BuildStateError(f"unknown status {value!r}: use one of {', '.join(STATUSES)}")
    return value


def checked_customer(value):
    if value is not None and value != INFRA and not CUSTOMER_KEY_PATTERN.fullmatch(value):
        raise BuildStateError(f"bad customer {value!r}: use a client key (letters, digits, - and _) or {INFRA}")
    return value


def build_path(build):
    return state_dir() / f"{checked_id('build', build)}.json"


@contextlib.contextmanager
def locked(build, create=False):
    path = build_path(build)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        raise BuildStateError(f"unknown build {build!r}: no {path}")
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def read_state(path, build):
    if not path.exists():
        raise BuildStateError(f"unknown build {build!r}: no {path}")
    try:
        state = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BuildStateError(f"build file {path} is not valid JSON: {exc}") from exc
    if not isinstance(state, dict):
        raise BuildStateError(f"build file {path} holds a {type(state).__name__}, expected an object")
    if state.get("schema") != SCHEMA:
        raise BuildStateError(f"build file {path} has schema {state.get('schema')!r}, expected {SCHEMA}")
    for key, kind in TOP_LEVEL.items():
        if not isinstance(state.get(key), kind):
            raise BuildStateError(f"build file {path} has no valid {key!r}")
    for task in state["tasks"]:
        if not isinstance(task, dict) or any(not isinstance(task.get(key), str) for key in TASK_KEYS):
            raise BuildStateError(f"build file {path} has a task missing one of {', '.join(TASK_KEYS)}")
    if "architecture" in state and not isinstance(state["architecture"], dict):
        raise BuildStateError(f"build file {path} has an architecture that is not an object")
    requests = state.get("requests", [])
    if not isinstance(requests, list) or any(not valid_request(r) for r in requests):
        raise BuildStateError(f"build file {path} has a request missing one of {', '.join(REQUEST_KEYS)} or task")
    return state


def valid_request(request):
    return (isinstance(request, dict) and all(isinstance(request.get(key), str) for key in REQUEST_KEYS)
            and (request.get("task") is None or isinstance(request["task"], str)))


def write_state(path, state):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    try:
        os.fchmod(fd, FILE_MODE)
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def find_task(state, task_id):
    for task in state["tasks"]:
        if task["id"] == task_id:
            return task
    raise BuildStateError(f"unknown task {task_id!r} in build {state['build']!r}")


def commit(path, state, at, entry):
    state["revision"] += 1
    state["updated_at"] = at
    state["history"].append({"at": at, **entry})
    write_state(path, state)
    return state["revision"]


def mutate(build, change):
    with locked(build) as path:
        state = read_state(path, build)
        at = now_iso()
        entry, message = change(state, at)
        revision = commit(path, state, at, entry)
    return f"ok {build} r{revision}: {message}"


def slug(text, fallback):
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return words[:SLUG_LENGTH].rstrip("-") or fallback


def create_build(build, title, customer=None, goal="", plan=None, now="", by=None):
    checked_customer(customer)
    with locked(build, create=True) as path:
        if path.exists():
            raise BuildStateError(f"build {build!r} already exists at {path}")
        at = now_iso()
        state = {
            "schema": SCHEMA,
            "build": build,
            "title": title,
            "revision": 0,
            "updated_at": at,
            "now": now or "",
            "customer": customer,
            "goal": goal or "",
            "plan": plan,
            "archived": False,
            "phases": [],
            "tasks": [],
            "history": [],
        }
        revision = commit(path, state, at, {"by": by or default_by(), "event": "init", "now": state["now"]})
    return f"ok {build} r{revision}: created {path}"


def cmd_init(args):
    return create_build(args.build, args.title, args.customer, args.goal, args.plan, args.now, args.by)


def free_task_id(state, title):
    base = slug(title, "task")
    taken = {task["id"] for task in state["tasks"]}
    candidate, number = base, 2
    while candidate in taken:
        candidate = f"{base[:SLUG_LENGTH - len(str(number)) - 1]}-{number}"
        number += 1
    return candidate


def add_task(build, title, phase, task_id=None, phase_title=None, owner=None, kind=None, destination=None,
             after=(), by=None, description=None, fail=None, strict=False, parts=None):
    by = by or default_by()
    title = (title or "").strip()
    if not title:
        raise BuildStateError("a task needs a title")
    if task_id is not None:
        checked_id("task", task_id)
    phase_id = checked_id("phase", phase)
    after = [checked_id("task", ref) for ref in after]
    added = {}

    def change(state, at):
        if state.get("archived"):
            raise BuildStateError(f"build {build!r} is archived; restore it to add tasks")
        new_id = task_id or free_task_id(state, title)
        if new_id in after:
            raise BuildStateError(f"task {new_id!r} cannot come after itself")
        if any(task["id"] == new_id for task in state["tasks"]):
            raise BuildStateError(f"task {new_id!r} already exists in build {build!r}")
        if strict:
            checked_refs(state, after)
        failure = checked_fail(state, fail, new_id)
        if not any(phase["id"] == phase_id for phase in state["phases"]):
            state["phases"].append({"id": phase_id, "title": phase_title or phase_id})
        task = {"id": new_id, "phase": phase_id, "title": title, "status": "not-started"}
        if owner:
            task["owner"] = owner
        if kind:
            task["kind"] = kind
        if destination:
            task["destination"] = destination
        if after:
            task["after"] = after
        if description and description.strip():
            task["description"] = checked_text("description", description, DESCRIPTION_LIMIT)
        if failure:
            task["fail"] = failure
        task.update(updated_at=at, updated_by=by, status_at=at)
        state["tasks"].append(task)
        if parts:
            link_task_parts(state, new_id, parts)
        added.update(task)
        entry = {"by": by, "event": "add", "task": new_id, "from": None, "to": "not-started"}
        return entry, f"added {new_id} to {phase_id}"

    message = mutate(build, change)
    return message, added


def cmd_add(args):
    fail = {"label": args.fail, "next": args.fail_next or FAIL_END} if args.fail else None
    message, _ = add_task(args.build, args.title, args.phase, args.task, args.phase_title, args.owner, args.kind,
                          args.destination, args.after, args.by, args.description, fail, parts=csv_ids(args.parts))
    return message


def checked_text(name, value, limit):
    if not isinstance(value, str):
        raise BuildStateError(f"{name} must be text")
    value = value.strip()
    if len(value) > limit:
        raise BuildStateError(f"{name} is longer than {limit} characters")
    return value


def checked_refs(state, refs):
    known = {task["id"] for task in state["tasks"]}
    missing = [ref for ref in refs if ref not in known]
    if missing:
        raise BuildStateError(f"unknown task {', '.join(missing)} in after: pick tasks in build {state['build']!r}")


def checked_fail(state, fail, task_id):
    if fail is None:
        return None
    if not isinstance(fail, dict):
        raise BuildStateError("fail must be an object with label and next")
    label = checked_text("failure path", fail.get("label") or "", FAIL_LIMIT)
    if not label:
        return None
    target = fail.get("next") or FAIL_END
    if target != FAIL_END and target != task_id and target not in {task["id"] for task in state["tasks"]}:
        raise BuildStateError(f"failure path goes back to unknown task {target!r}: use a task id or {FAIL_END}")
    return {"label": label, "next": target}


def depends_on(state, task_id, target):
    after = {task["id"]: task.get("after", []) for task in state["tasks"]}
    seen, stack = set(), list(after.get(task_id, []))
    while stack:
        ref = stack.pop()
        if ref == target:
            return True
        if ref not in seen:
            seen.add(ref)
            stack.extend(after.get(ref, []))
    return False


def edit_task(build, task_id, changes, by=None):
    unknown = set(changes) - set(EDITABLE)
    if unknown:
        raise BuildStateError(f"cannot edit {', '.join(sorted(unknown))}: use {', '.join(EDITABLE)}")
    by = by or default_by()

    def change(state, at):
        if state.get("archived"):
            raise BuildStateError(f"build {build!r} is archived; restore it to edit tasks")
        task = find_task(state, task_id)
        done = []
        if "title" in changes:
            title = checked_text("title", changes["title"] or "", 200)
            if not title:
                raise BuildStateError("a task needs a title")
            task["title"] = title
            done.append("title")
        if "description" in changes:
            text = checked_text("description", changes["description"] or "", DESCRIPTION_LIMIT)
            if text:
                task["description"] = text
            else:
                task.pop("description", None)
            done.append("description")
        if "after" in changes:
            refs = changes["after"] or []
            if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
                raise BuildStateError("after must be a list of task ids")
            refs = list(dict.fromkeys(refs))
            if task_id in refs:
                raise BuildStateError(f"task {task_id!r} cannot come after itself")
            checked_refs(state, refs)
            looped = [ref for ref in refs if depends_on(state, ref, task_id)]
            if looped:
                raise BuildStateError(f"{', '.join(looped)} already comes after {task_id}; that would make a loop")
            if refs:
                task["after"] = refs
            else:
                task.pop("after", None)
            done.append("after")
        if "phase" in changes and changes["phase"]:
            phase_id = checked_id("phase", changes["phase"])
            if not any(phase["id"] == phase_id for phase in state["phases"]):
                state["phases"].append({"id": phase_id, "title": changes.get("phase_title") or phase_id})
            task["phase"] = phase_id
            done.append("phase")
        if "fail" in changes:
            failure = checked_fail(state, changes["fail"], task_id)
            if failure:
                task["fail"] = failure
            else:
                task.pop("fail", None)
            done.append("failure path")
        if "parts" in changes:
            refs = changes["parts"] or []
            if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
                raise BuildStateError("parts must be a list of architecture part ids")
            link_task_parts(state, task_id, refs)
            done.append("parts")
        for key in ("kind", "destination"):
            if key in changes:
                value = (changes[key] or "").strip()
                if value:
                    task[key] = value
                else:
                    task.pop(key, None)
                done.append(key)
        if not done:
            raise BuildStateError("nothing to change")
        task["updated_at"] = at
        task["updated_by"] = by
        entry = {"by": by, "event": "edit", "task": task_id, "fields": done}
        return entry, f"{task_id} edited: {', '.join(done)}"

    return mutate(build, change)


def add_comment(build, task_id, text, by=None):
    by = by or default_by()
    text = checked_text("comment", text or "", COMMENT_LIMIT)
    if not text:
        raise BuildStateError("a comment needs text")
    made = {}

    def change(state, at):
        task = find_task(state, task_id)
        comments = task.setdefault("comments", [])
        comment = {"id": f"c{len(comments) + 1}", "at": at, "by": by, "text": text}
        comments.append(comment)
        made.update(comment)
        entry = {"by": by, "event": "comment", "task": task_id, "comment": comment["id"]}
        return entry, f"{task_id} comment {comment['id']}"

    message = mutate(build, change)
    return message, made


def mark_briefed(build, task_id, by=None):
    def change(state, at):
        task = find_task(state, task_id)
        task.update(briefed_at=at, briefed_comments=len(task.get("comments", [])))
        return {"by": by or default_by(), "event": "briefed", "task": task_id}, f"{task_id} briefed"

    return mutate(build, change)


def comments_since_brief(task):
    return task.get("comments", [])[task.get("briefed_comments", 0):]


def trash_dir():
    return state_dir() / TRASH


def trash_stamp():
    return datetime.datetime.now().strftime("%Y%m%dT%H%M%S%f")


def write_envelope(name, envelope):
    folder = trash_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    write_state(path, envelope)
    return path


def delete_task(build, task_id, by=None):
    by = by or default_by()
    moved = {}

    def change(state, at):
        task = find_task(state, task_id)
        busy = [r["id"] for r in active_requests(state) if r["task"] == task_id]
        if busy:
            raise BuildStateError(f"task {task_id!r} has requests {', '.join(busy)} pending or running; cancel or finish them first")
        if task["status"] == "running":
            raise BuildStateError(f"task {task_id!r} is running; stop its worker before deleting it")
        refs = [t["id"] for t in state["tasks"] if task_id in t.get("after", [])]
        fail_refs = [t["id"] for t in state["tasks"] if t.get("fail", {}).get("next") == task_id and t["id"] != task_id]
        phase = next((p for p in state["phases"] if p["id"] == task["phase"]), {"id": task["phase"], "title": task["phase"]})
        name = f"{build}~{task_id}~{trash_stamp()}"
        write_envelope(name, {"kind": "task", "build": build, "deleted_at": at, "by": by, "task": task,
                              "phase": phase, "refs": refs, "fail_refs": fail_refs})
        state["tasks"].remove(task)
        arch_prune_station(state, task_id)
        for other in state["tasks"]:
            if task_id in other.get("after", []):
                other["after"] = [ref for ref in other["after"] if ref != task_id]
                if not other["after"]:
                    other.pop("after")
            if other.get("fail", {}).get("next") == task_id:
                other["fail"]["next"] = FAIL_END
        moved["trash"] = name
        entry = {"by": by, "event": "delete", "task": task_id, "trash": name}
        return entry, f"{task_id} moved to trash"

    message = mutate(build, change)
    return message, moved["trash"]


def delete_build(build, by=None):
    by = by or default_by()
    with locked(build) as path:
        state = read_state(path, build)
        busy = [r["id"] for r in active_requests(state)]
        if busy:
            raise BuildStateError(f"build {build!r} has requests {', '.join(busy)} pending or running; cancel or finish them first")
        name = f"{build}~{trash_stamp()}"
        write_envelope(name, {"kind": "project", "build": build, "deleted_at": now_iso(), "by": by, "state": state})
        path.unlink()
    return f"ok {build}: moved to trash", name


def read_envelope(entry):
    if not isinstance(entry, str) or not TRASH_ID.fullmatch(entry):
        raise BuildStateError(f"bad trash entry {entry!r}")
    path = trash_dir() / f"{entry}.json"
    try:
        envelope = json.loads(path.read_text())
    except FileNotFoundError:
        raise BuildStateError(f"no trash entry {entry!r}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BuildStateError(f"trash entry {entry!r} is not valid JSON: {exc}") from exc
    if not isinstance(envelope, dict) or envelope.get("kind") not in ("task", "project"):
        raise BuildStateError(f"trash entry {entry!r} is not a task or project")
    return path, envelope


def list_trash():
    rows = []
    folder = trash_dir()
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        try:
            _, envelope = read_envelope(path.stem)
        except BuildStateError:
            continue
        item = envelope.get("task") if envelope["kind"] == "task" else envelope.get("state")
        rows.append({"entry": path.stem, "kind": envelope["kind"], "build": envelope.get("build"),
                     "title": (item or {}).get("title", ""), "deleted_at": envelope.get("deleted_at"),
                     "by": envelope.get("by")})
    return sorted(rows, key=lambda row: row["deleted_at"] or "", reverse=True)


def restore_trash(entry, by=None):
    by = by or default_by()
    path, envelope = read_envelope(entry)
    build = checked_id("build", envelope.get("build") or "")
    if envelope["kind"] == "project":
        with locked(build, create=True) as target:
            if target.exists():
                raise BuildStateError(f"build {build!r} exists again; rename or delete it before restoring")
            state = envelope["state"]
            commit(target, state, now_iso(), {"by": by, "event": "restore", "trash": entry})
            path.unlink()
        return f"ok {build}: restored from trash"
    task = envelope["task"]

    def change(state, at):
        if any(t["id"] == task["id"] for t in state["tasks"]):
            raise BuildStateError(f"task {task['id']!r} exists again in build {build!r}")
        if not any(p["id"] == task["phase"] for p in state["phases"]):
            state["phases"].append(envelope.get("phase") or {"id": task["phase"], "title": task["phase"]})
        known = {t["id"] for t in state["tasks"]}
        task["after"] = [ref for ref in task.get("after", []) if ref in known]
        if not task["after"]:
            task.pop("after")
        if task.get("fail", {}).get("next") not in (None, FAIL_END, task["id"], *known):
            task["fail"]["next"] = FAIL_END
        state["tasks"].append(task)
        for other in state["tasks"]:
            if other["id"] in envelope.get("refs", []) and task["id"] not in other.get("after", []):
                other.setdefault("after", []).append(task["id"])
            if other["id"] in envelope.get("fail_refs", []) and other.get("fail"):
                other["fail"]["next"] = task["id"]
        entry_ = {"by": by, "event": "restore", "task": task["id"], "trash": entry}
        return entry_, f"{task['id']} restored from trash"

    message = mutate(build, change)
    path.unlink()
    return message


def set_task(build, task_id, status, note=None, now=None, by=None):
    status = checked_status(status)
    by = by or default_by()

    def change(state, at):
        task = find_task(state, task_id)
        previous = task["status"]
        task["status"] = status
        task["status_at"] = at
        task["updated_at"] = at
        task["updated_by"] = by
        if note is not None:
            task["note"] = note
        if now is not None:
            state["now"] = now
        entry = {"by": by, "event": "set", "task": task_id, "from": previous, "to": status}
        if note is not None:
            entry["note"] = note
        if now is not None:
            entry["now"] = now
        return entry, f"{task_id} {previous} -> {status}"

    return mutate(build, change)


def extract_links(text, kinds=("pr", "local")):
    found = []
    for match in URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(".,;:")
        pr = PR_URL_RE.match(url)
        if pr and "pr" in kinds:
            found.append({"label": f"Open PR #{pr.group(1)}", "url": pr.group(0)})
    if "local" in kinds:
        for match in LOCAL_HTML_RE.finditer(text or ""):
            path = os.path.expanduser(match.group(1))
            found.append({"label": "Open review page (local file)", "url": pathlib.Path(path).as_uri()})
    return merge_links([], found)


def merge_links(existing, found):
    merged = list(existing)
    for link in found:
        if len(merged) >= LINK_LIMIT:
            break
        if all(link["url"] != have.get("url") for have in merged):
            merged.append(link)
    return merged


def add_links(build, task_id, links, by=None):
    by = by or default_by()
    current = find_task(read_state(build_path(build), build), task_id).get("links", [])
    if merge_links(current, links) == current:
        return None

    def change(state, at):
        task = find_task(state, task_id)
        before = len(task.get("links", []))
        task["links"] = merge_links(task.get("links", []), links)
        task["updated_by"] = by
        entry = {"by": by, "event": "links", "task": task_id, "added": task["links"][before:]}
        return entry, f"{task_id} gained {len(task['links']) - before} link(s)"

    return mutate(build, change)


def result_note(task, status, line):
    if status == "done" and queue_mode(task) == "deploy" and task.get("destination"):
        return f"deployed to {task['destination']}: {line}"
    return line


def record_result(build, task_id, status, line, source, expect_at=None, by=None, links=(), now=None, run=None):
    status = checked_status(status)
    by = by or default_by()

    def change(state, at):
        task = find_task(state, task_id)
        if task["status"] != "running" or (expect_at is not None and task.get("status_at") != expect_at):
            raise BuildStateError(f"task {task_id!r} changed before its result could be recorded")
        worker = (task.get("launch") or {}).get("name")
        note = result_note(task, status, line)
        task.update(status=status, status_at=at, updated_at=at, updated_by=by, note=note,
                    result={"line": line, "status": status, "source": source, "worker": worker, "at": at})
        if links:
            task["links"] = merge_links(task.get("links", []), links)
        entry = {"by": by, "event": "result", "task": task_id, "from": "running", "to": status, "note": note,
                 "source": source}
        if now:
            state["now"] = now
            entry["now"] = now
        message = f"{task_id} running -> {status} from {source}"
        if run:
            record = {"label": run.get("label") or next_run_label(state), "status": run["status"],
                      "result": run["result"][:RUN_RESULT_LIMIT], "scores": checked_scores(run["scores"]), "at": at,
                      "by": by, "source": source}
            task["runs"] = merged_runs(task, record)
            entry["run"] = record["label"]
            message += f", {record['label']} recorded"
        return entry, message

    return mutate(build, change)


RUN_STATUSES = ("pass", "fail", "blocked")
RUN_LABEL_LIMIT = 60
RUN_RESULT_LIMIT = 1_200
RUN_LIMIT = 100
SCORE_KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}")
SCORE_VALUE = re.compile(r"\d{1,6}(?:/\d{1,6})?%?")
SCORE_LIMIT = 12
RUN_NUMBER = re.compile(r"^run\s+(\d+)", re.I)


def checked_scores(scores):
    if len(scores) > SCORE_LIMIT:
        raise BuildStateError(f"at most {SCORE_LIMIT} scores per run")
    for key, value in scores.items():
        if not SCORE_KEY.fullmatch(key) or not SCORE_VALUE.fullmatch(value):
            raise BuildStateError(f"bad score {key}={value}: use name=24/26, name=6 or name=90%")
    return dict(scores)


def parse_scores(words):
    scores = {}
    for word in words or []:
        key, sep, value = word.partition("=")
        if not sep:
            raise BuildStateError(f"bad score {word!r}: use name=value, for example practice=24/26")
        scores[key.strip().lower()] = value.strip()
    return checked_scores(scores)


def checked_run_at(value):
    if value is None:
        return None
    at = parsed_time(value)
    if at is None:
        raise BuildStateError(f"bad --at {value!r}: use an ISO date and time such as 2026-12-03T20:30:00+08:00")
    if at.tzinfo is None:
        at = at.astimezone()
    return at.isoformat(timespec="seconds")


def next_run_label(state):
    numbers = [int(m.group(1)) for task in state["tasks"] for run in task.get("runs", [])
               for m in [RUN_NUMBER.match(run.get("label", ""))] if m]
    return f"Run {max(numbers, default=0) + 1}"


def merged_runs(task, record):
    runs = [run for run in task.get("runs", []) if run.get("label") != record["label"]]
    runs.append(record)
    runs.sort(key=lambda run: parsed_time(run["at"]) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc))
    return runs[-RUN_LIMIT:]


def add_run(build, task_id, status, result, label=None, scores=None, at=None, by=None, source=None):
    if status not in RUN_STATUSES:
        raise BuildStateError(f"bad run status {status!r}; use {', '.join(RUN_STATUSES)}")
    result = checked_text("result", result, RUN_RESULT_LIMIT)
    scores = checked_scores(scores or {})
    at_run = checked_run_at(at)
    by = by or default_by()

    def change(state, at):
        task = find_task(state, task_id)
        name = checked_text("label", label, RUN_LABEL_LIMIT) if label else next_run_label(state)
        record = {"label": name, "status": status, "result": result, "scores": scores, "at": at_run or at, "by": by}
        if source:
            record["source"] = source
        replaced = any(run.get("label") == name for run in task.get("runs", []))
        task["runs"] = merged_runs(task, record)
        task["updated_at"] = at
        task["updated_by"] = by
        entry = {"by": by, "event": "run", "task": task_id, "label": name, "status": status, "scores": scores}
        return entry, f"{task_id} {'replaced' if replaced else 'added'} {name} ({status})"

    return mutate(build, change)


def runs_view(state):
    titles = {task["id"]: task["title"] for task in state["tasks"]}
    runs = [{**run, "task": task["id"], "task_title": titles[task["id"]]}
            for task in state["tasks"] for run in task.get("runs", []) if isinstance(run, dict) and run.get("at")]
    return sorted(runs, key=lambda run: parsed_time(run["at"]) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc),
                  reverse=True)


def cmd_run(args):
    return add_run(args.build, args.task, args.status, args.result, label=args.label, scores=parse_scores(args.scores),
                   at=args.at, by=args.by)


def cmd_edit(args):
    changes = {key: getattr(args, key) for key in ("kind", "destination") if getattr(args, key) is not None}
    if args.parts is not None:
        changes["parts"] = csv_ids(args.parts)
    return edit_task(args.build, args.task, changes, args.by)


def cmd_set(args):
    return set_task(args.build, args.task, args.status, args.note, args.now, args.by)


def held(task):
    return bool(task.get("hold")) and task["status"] not in FINISHED


def hold_task(build, task_id, reason, resource=None, by=None):
    reason = checked_text("reason", reason, HOLD_LIMIT)
    if not reason:
        raise BuildStateError("a hold needs a reason")
    resource = checked_text("resource", resource, RESOURCE_LIMIT) if resource is not None else ""
    by = by or default_by()

    def change(state, at):
        task = find_task(state, task_id)
        if task["status"] in FINISHED:
            raise BuildStateError(f"task {task_id!r} is {task['status']}; there is nothing to hold")
        task["hold"] = {"reason": reason, "by": by, "at": at, **({"resource": resource} if resource else {})}
        task["updated_at"] = at
        task["updated_by"] = by
        entry = {"by": by, "event": "hold", "task": task_id, "reason": reason, **({"resource": resource} if resource else {})}
        return entry, f"{task_id} held: {reason}"

    return mutate(build, change)


def release_task(build, task_id, by=None):
    by = by or default_by()

    def change(state, at):
        task = find_task(state, task_id)
        if not task.get("hold"):
            raise BuildStateError(f"task {task_id!r} is not held")
        hold = task.pop("hold")
        task["updated_at"] = at
        task["updated_by"] = by
        return {"by": by, "event": "release", "task": task_id, "reason": hold["reason"]}, f"{task_id} released"

    return mutate(build, change)


def cmd_hold(args):
    return hold_task(args.build, args.task, args.reason, args.on, args.by)


def cmd_release(args):
    return release_task(args.build, args.task, args.by)


def update_meta(build, changes, by=None):
    changes = {key: value for key, value in changes.items() if value is not None}
    unknown = set(changes) - set(META_KEYS)
    if unknown:
        raise BuildStateError(f"cannot change {', '.join(sorted(unknown))}: use {', '.join(META_KEYS)}")
    if not changes:
        raise BuildStateError(f"pass at least one of {', '.join(META_KEYS)}")
    if "title" in changes and not changes["title"].strip():
        raise BuildStateError("a build needs a title")
    checked_customer(changes.get("customer"))
    by = by or default_by()

    def change(state, at):
        if "customer" in changes:
            launched = {launch_customer(t["launch"]) for t in state["tasks"] if t.get("launch")}
            if launched - {changes["customer"]}:
                raise BuildStateError(f"build {build!r} has launch records for {', '.join(sorted(launched))}; "
                                      "one build serves one customer")
        state.update(changes)
        entry = {"by": by, "event": "meta", **changes}
        return entry, ", ".join(f"{key} = {value}" for key, value in changes.items())

    return mutate(build, change)


def cmd_meta(args):
    return update_meta(args.build, {key: getattr(args, key) for key in META_KEYS}, args.by)


def set_archived(build, archived, by=None):
    by = by or default_by()

    def change(state, at):
        if archived and active_requests(state):
            busy = ", ".join(r["id"] for r in active_requests(state))
            raise BuildStateError(f"build {build!r} has requests {busy} pending or running; cancel or finish them first")
        state["archived"] = archived
        entry = {"by": by, "event": "archive" if archived else "restore"}
        return entry, "archived" if archived else "restored"

    return mutate(build, change)


def cmd_archive(args):
    return set_archived(args.build, True, args.by)


def cmd_restore(args):
    return set_archived(args.build, False, args.by)


def launch_customer(record):
    return INFRA if record["mode"] == "infra" else record["customer"]


def build_customers(state, skip_task=None):
    customers = {launch_customer(t["launch"]) for t in state["tasks"] if t.get("launch") and t["id"] != skip_task}
    if state.get("customer"):
        customers.add(state["customer"])
    return customers


def save_launch(build, task_id, record, by=None):
    by = by or default_by()

    def change(state, at):
        task = find_task(state, task_id)
        others = build_customers(state, skip_task=task_id) - {launch_customer(record)}
        if others:
            raise BuildStateError(f"build {build!r} serves {', '.join(sorted(others))}; "
                                  f"a launch for {launch_customer(record)} would mix customers")
        task["launch"] = record
        task["updated_at"] = at
        task["updated_by"] = by
        entry = {"by": by, "event": "launch", "task": task_id, "worker": record["name"]}
        return entry, f"{task_id} launches worker {record['name']}"

    return mutate(build, change)


def attach_worker(build, task_id, name, by=None, stalled=None):
    if not isinstance(name, str) or not WORKER_NAME_PATTERN.fullmatch(name):
        raise BuildStateError(f"bad worker name {name!r}: use 1 to 32 of a-z 0-9 - _")
    by = by or default_by()

    def change(state, at):
        if state.get("archived"):
            raise BuildStateError(f"build {build!r} is archived; restore it first")
        customer = state.get("customer")
        if not customer:
            raise BuildStateError(f"build {build!r} has no customer; set it before attaching a worker")
        task = find_task(state, task_id)
        if task_id not in available_actions(state, stalled)["attach"]:
            raise BuildStateError(f"attach does not apply to task {task_id!r} ({task['status']}) now")
        record = {"mode": "infra" if customer == INFRA else "customer",
                  "customer": None if customer == INFRA else customer, "name": name, "task_file": None,
                  "billing": "api", "model": None, "effort": None, "worktree": None, "cwd": None, "attached": True}
        previous = task["status"]
        task.update(launch=record, status="running", status_at=at, updated_at=at, updated_by=by, briefed_at=at,
                    briefed_comments=len(task.get("comments", [])), note=f"attached to worker {name} by {by}")
        entry = {"by": by, "event": "attach", "task": task_id, "worker": name, "from": previous, "to": "running"}
        return entry, f"{task_id} attached to worker {name}"

    return mutate(build, change)


def link_live_worker(build, task_id, name, by=None):
    by = by or default_by()

    def change(state, at):
        task = find_task(state, task_id)
        customer = state.get("customer")
        previous = (task.get("launch") or {}).get("name")
        task["launch"] = {"mode": "infra" if customer == INFRA else "customer",
                          "customer": None if customer == INFRA else customer, "name": name, "task_file": None,
                          "billing": "api", "model": None, "effort": None, "worktree": None, "cwd": None,
                          "attached": True}
        task["updated_at"] = at
        task["updated_by"] = by
        entry = {"by": by, "event": "link-worker", "task": task_id, "worker": name, "previous": previous}
        return entry, f"{task_id} linked to live worker {name}"

    return mutate(build, change)


def launch_record(args):
    if not WORKER_NAME_PATTERN.fullmatch(args.name):
        raise BuildStateError(f"bad worker name {args.name!r}: use 1 to 32 of a-z 0-9 - _")
    if args.customer and not CUSTOMER_KEY_PATTERN.fullmatch(args.customer):
        raise BuildStateError(f"bad customer key {args.customer!r}")
    task_file = pathlib.Path(args.task_file).expanduser().resolve()
    if not task_file.is_file():
        raise BuildStateError(f"task file {task_file} does not exist")
    record = {
        "mode": "infra" if args.infra else "customer",
        "customer": args.customer,
        "name": args.name,
        "task_file": str(task_file),
        "billing": args.billing,
        "model": args.model,
        "effort": args.effort,
        "worktree": str(pathlib.Path(args.worktree).expanduser().resolve()) if args.worktree else None,
        "cwd": str(pathlib.Path(args.cwd).expanduser().resolve()) if args.cwd else None,
    }
    return record


def cmd_launch(args):
    return save_launch(args.build, args.task, launch_record(args), args.by)


def phase_rank(state):
    return {phase["id"]: rank for rank, phase in enumerate(state["phases"])}


def after_done(state, task):
    status = {t["id"]: t["status"] for t in state["tasks"]}
    return all(status[ref] in FINISHED for ref in task.get("after", []) if ref in status)


def is_ready(state, task):
    ranks = phase_rank(state)
    mine = ranks.get(task["phase"], len(ranks))
    for other in state["tasks"]:
        if ranks.get(other["phase"], len(ranks)) < mine and other["status"] not in FINISHED:
            return False
    return after_done(state, task)


def can_start(state, task):
    return task["status"] == "not-started" and bool(task.get("launch")) and not held(task) and is_ready(state, task)


def task_words(task):
    return f"{task['title']} {task['id'].replace('-', ' ')}"


def queue_mode(task):
    if task.get("kind") in NEVER_QUEUE_KINDS or NEVER_QUEUE_WORDS.search(task_words(task)):
        return None
    if task.get("kind") in DEPLOY_KINDS or DEPLOY_WORDS.search(task_words(task)):
        return "deploy"
    return "build"


def queued_deploy(task):
    return bool(task.get("launch")) and task["launch"].get("queued_mode") == "deploy"


def waiting_on(state, task):
    status = {t["id"]: t for t in state["tasks"]}
    return [status[ref] for ref in task.get("after", []) if ref in status and status[ref]["status"] not in FINISHED]


def earlier_phase_open(state, task):
    ranks = phase_rank(state)
    mine = ranks.get(task["phase"], len(ranks))
    titles = {phase["id"]: phase["title"] for phase in state["phases"]}
    open_phases = [other["phase"] for other in state["tasks"]
                   if ranks.get(other["phase"], len(ranks)) < mine and other["status"] not in FINISHED]
    return titles.get(open_phases[0], open_phases[0]) if open_phases else None


def start_blocker(state, task, stalled=None):
    if task["status"] in FINISHED or (task["status"] == "running" and not stalled):
        return None
    if held(task):
        return hold_text(task["hold"])
    pending = waiting_on(state, task)
    if pending:
        return "Waits on " + "; ".join(f"{t['title']} ({t['status']})" for t in pending)
    if task.get("launch") and task["status"] == "not-started" and earlier_phase_open(state, task):
        return f"Waits for {earlier_phase_open(state, task)} to finish"
    if not task.get("launch") and not state.get("customer"):
        return "Set the project's client before starting a worker"
    if not task.get("launch") and not queue_mode(task):
        return "A message, decision or delete task is yours to do; no worker starts for it"
    return None


def can_queue(state, task, stalled=False):
    mode = queue_mode(task)
    if not mode or not state.get("customer") or held(task):
        return False
    fresh = task["status"] in (("not-started", "running") if stalled else ("not-started",)) and not task.get("launch")
    retry = mode == "deploy" and task["status"] in ("failed", "blocked") and queued_deploy(task)
    if not (fresh or retry):
        return False
    return mode == "deploy" or after_done(state, task)


def can_approve(task):
    return task["status"] == "needs-you" or (task.get("kind") == "decide" and task["status"] in ("not-started", "blocked", "failed"))


def seal_warning(state, task):
    direct = [t["title"] for t in waiting_on(state, task)]
    if len(direct) == 1:
        return f"{direct[0]} hasn't finished"
    if len(direct) == 2:
        return f"{direct[0]} and {direct[1]} haven't finished"
    if direct:
        return f"{len(direct)} stations it arrives after haven't finished, including {direct[0]}"
    ranks = phase_rank(state)
    mine = ranks.get(task["phase"], len(ranks))
    earlier = [t["title"] for t in state["tasks"]
               if ranks.get(t["phase"], len(ranks)) < mine and t["status"] not in FINISHED]
    if not earlier:
        return None
    if len(earlier) == 1:
        return f"{earlier[0]} hasn't finished"
    return f"{len(earlier)} stations on earlier lines haven't finished, including {earlier[0]}"


def task_actions(state, task, stall=None):
    actions = []
    status = task["status"]
    launch = bool(task.get("launch"))
    if can_approve(task):
        actions.append("approve")
    if can_start(state, task):
        actions.append("start")
    if launch and status == "blocked":
        actions.append("resume")
    if launch and status == "running" and (stall is None or stall.get("live")):
        actions.append("resume")
    restartable = ("failed", "blocked", "running") if stall else ("failed", "blocked")
    if launch and status in restartable and not queued_deploy(task):
        actions.append("restart")
    if can_queue(state, task, stalled=bool(stall) and launch):
        actions.append("queue-deploy" if queue_mode(task) == "deploy" else "queue")
    return actions


def can_attach(task, stall=None):
    unlinked = task["status"] == "running" and not task.get("launch")
    return task["status"] not in FINISHED and (task["status"] != "running" or bool(stall) or unlinked)


def active_requests(state):
    return [r for r in state.get("requests", []) if r["state"] in ACTIVE_REQUEST_STATES]


def waiting(request):
    return request["state"] == "pending" and request["kind"] in QUEUED_KINDS and request["task"] is not None


def available_actions(state, stalled=None):
    stalled = stalled or {}
    busy = {r["task"] for r in active_requests(state)}
    cancellable = {r["task"] for r in state.get("requests", []) if waiting(r)}
    tasks = {t["id"]: (["cancel"] if t["id"] in cancellable else [] if t["id"] in busy
                       else task_actions(state, t, stalled.get(t["id"])))
             for t in state["tasks"]}
    blocked = {t["id"]: reason for t in state["tasks"] if t["id"] not in busy
               for reason in [start_blocker(state, t, stalled.get(t["id"]))] if reason}
    attach = sorted(t["id"] for t in state["tasks"] if t["id"] not in busy and can_attach(t, stalled.get(t["id"])))
    warnings = {task_id: warning for task_id, actions in tasks.items() if {"approve", "queue-deploy"} & set(actions)
                for warning in [seal_warning(state, next(t for t in state["tasks"] if t["id"] == task_id))] if warning}
    startable = any("start" in actions for actions in tasks.values())
    return {"build": ["start"] if startable and None not in busy else [], "tasks": tasks, "blocked": blocked,
            "attach": attach, "warnings": warnings}


def hold_word(hold):
    if hold.get("resource"):
        return f"held until {hold['resource']} is free"
    return f"held by {hold.get('by') or 'your agent'}"


def hold_heading(hold):
    word = hold_word(hold)
    return f"{word[0].upper()}{word[1:]}"


def hold_text(hold):
    return f"{hold_heading(hold)}: {hold['reason']}"


def queued_ranks(state):
    return {r["task"]: rank for rank, r in enumerate(sorted((r for r in state.get("requests", []) if waiting(r)),
                                                            key=request_order), 1)}


def blockers(state, task):
    pending = waiting_on(state, task)
    if pending:
        return pending
    if not task.get("launch") or task["status"] != "not-started":
        return []
    ranks = phase_rank(state)
    mine = ranks.get(task["phase"], len(ranks))
    earlier = [t for t in state["tasks"] if ranks.get(t["phase"], len(ranks)) < mine and t["status"] not in FINISHED]
    if not earlier:
        return []
    first = min(ranks.get(t["phase"], len(ranks)) for t in earlier)
    return [t for t in earlier if ranks.get(t["phase"], len(ranks)) == first]


def yours_to_do(task):
    return task.get("kind") == "decide" or not queue_mode(task)


def station_state(state, task, stalled=None, queued=None):
    stalled, queued = stalled or {}, queued or {}
    status = task["status"]
    if status in FINISHED:
        return "done"
    if status == "running":
        return "stalled" if task["id"] in stalled else "running"
    if held(task):
        return "held"
    if status in STUCK:
        return status
    if task["id"] in queued:
        return "queued"
    if blockers(state, task):
        return "waiting"
    return "needs-you" if yours_to_do(task) else "ready"


def station_word(state, task, kind, stalled=None, queued=None):
    worker = (task.get("launch") or {}).get("name")
    if kind == "running":
        return f"running, worker {worker}" if worker else "running"
    if kind == "stalled":
        return f"stalled: {(stalled or {})[task['id']]['reason']}"
    if kind == "needs-you":
        if task["status"] == "needs-you":
            return "needs your approval"
        return "needs your decision" if task.get("kind") == "decide" else "yours to do"
    if kind == "held":
        return hold_word(task["hold"])
    if kind == "queued":
        return f"queued, number {(queued or {})[task['id']]}"
    if kind == "ready":
        return "ready, nobody has started it"
    return {"failed": "failed", "blocked": "blocked", "waiting": "waiting"}.get(kind, kind)


def station_item(state, task, stalled=None, queued=None):
    kind = station_state(state, task, stalled, queued)
    return {"task": task["id"], "title": task["title"], "state": kind,
            "word": station_word(state, task, kind, stalled, queued),
            "worker": (task.get("launch") or {}).get("name"), "moving": kind in MOVING}


def chain_roots(state, task, stalled=None, queued=None):
    found, seen = [], {task["id"]}

    def walk(current, path):
        for blocker in blockers(state, current):
            if blocker["id"] in seen:
                continue
            seen.add(blocker["id"])
            kind = station_state(state, blocker, stalled, queued)
            if kind == "waiting":
                walk(blocker, path + [blocker["id"]])
            else:
                found.append((blocker, path + [blocker["id"]]))

    walk(task, [])
    found.sort(key=lambda pair: ROOT_ORDER.index(station_state(state, pair[0], stalled, queued)))
    return found


def joined(titles):
    if len(titles) <= 2:
        return " and ".join(titles)
    return f"{', '.join(titles[:-1])} and {titles[-1]}"


def unblock_text(task, root, direct, queued_start):
    kind, title = root["state"], root["title"]
    if kind not in MOVING:
        return {"stalled": f"Needs {title}'s worker nudged or restarted.",
                "needs-you": f"Needs you on {title}.",
                "failed": f"Needs {title} fixed or restarted.",
                "blocked": f"Needs {title} unblocked.",
                "held": f"Needs the hold on {title} released.",
                "ready": f"Needs {title} started."}[kind]
    if len(root["path"]) == 1:
        if queued_start:
            return f"Starts automatically when {title} finishes."
        if task.get("launch"):
            return f"Can start the moment {title} finishes; its brief is already written."
        if yours_to_do(task):
            return f"Comes to you when {title} finishes."
        return f"Becomes ready when {title} finishes; no worker brief is saved yet."
    between = joined([d["title"] for d in direct])
    then = ("It then starts automatically." if queued_start else "Its brief is already written." if task.get("launch")
            else "Then it comes to you." if yours_to_do(task) else "No worker brief is saved yet.")
    return f"Nothing to do yet: {title} is {kind}, then {between} {'has' if len(direct) == 1 else 'have'} to finish. {then}"


def explain(state, task, stalled=None, queued=None):
    stalled, queued = stalled or {}, queued or {}
    kind = station_state(state, task, stalled, queued)
    if kind in ("done", "running"):
        return None
    me = station_item(state, task, stalled, queued)
    direct = [station_item(state, t, stalled, queued) for t in blockers(state, task)]
    roots = [{**station_item(state, t, stalled, queued), "path": path} for t, path in chain_roots(state, task, stalled, queued)]
    root = roots[0] if roots else None
    queued_start = task["id"] in queued
    also = f" It also waits on {joined([d['title'] for d in direct])}." if direct else ""
    if kind == "held":
        why = f"{hold_text(task['hold'])}.{also}"
        unblock = "Starts automatically when the hold is released." if queued_start else "Can start when the hold is released."
        line = hold_text(task["hold"])
    elif kind == "stalled":
        reason = stalled[task["id"]]["reason"]
        why = f"Its worker {me['worker']} stopped: {reason}." if me["worker"] else f"Nobody is working on it: {reason}."
        unblock = "Needs a nudge or a restart."
        line = f"Stalled: {stalled[task['id']]['reason']}"
    elif kind == "needs-you":
        why = {"needs your approval": "It is waiting for your approval.",
               "needs your decision": "It is your decision; no worker runs it."}.get(me["word"], "It is yours to do; no worker runs it.")
        unblock = {"needs your approval": "Approve it here once it is done.",
                   "needs your decision": "Make the call, then approve it here."}.get(me["word"], "Do it yourself, then mark it done.")
        line = me["word"].capitalize()
    elif kind in ("failed", "blocked"):
        note = (task.get("note") or "").split(". ")[0].strip()
        why = f"It {kind}{': ' + note if note else ''}."
        unblock = "Needs a fix or a restart." if kind == "failed" else "Needs whatever blocks it cleared, then a resume."
        line = f"{kind.capitalize()}{': ' + note if note else ''}"
    elif kind == "queued" and not direct:
        why = f"It is queued at number {queued[task['id']]}, waiting for a free worker slot."
        unblock = "Starts automatically when a slot frees up."
        line = f"Queued, number {queued[task['id']]}"
    elif kind == "ready":
        why = "Nothing blocks it, but nobody has started it."
        unblock = "Needs Start worker." if task.get("launch") or queue_mode(task) else "Do it yourself, then mark it done."
        line = "Ready, nobody has started it"
    else:
        first = direct[0]
        if root is None or root["task"] == first["task"] and len(direct) == 1:
            why = f"Waits on {first['title']} ({root['word'] if root else first['word']})."
        elif len(root["path"]) > 1:
            why = (f"Waits on {joined([d['title'] for d in direct])}, which "
                   f"{'waits' if len(direct) == 1 else 'wait'} on {root['title']} ({root['word']}).")
        else:
            why = f"Waits on {joined([d['title'] for d in direct])}. The one to watch is {root['title']} ({root['word']})."
        if queued_start:
            why = f"Queued at number {queued[task['id']]}. {why}"
        unblock = unblock_text(task, root, direct, queued_start) if root else "Starts when the stations it waits on finish."
        short = root["word"].split(":")[0] if root else first["word"]
        line = (f"Waits on {first['title']}, {short}" if root and root["task"] == first["task"]
                else f"Waits on {first['title']}, behind {root['title']} ({short})" if root
                else f"Waits on {first['title']}")
    return {"state": kind, "why": why, "unblock": unblock, "line": line, "direct": direct, "roots": roots,
            "root": root, "queued_start": queued_start}


def explain_all(state, stalled=None, queued=None):
    queued = queued if queued is not None else queued_ranks(state)
    return {task["id"]: found for task in state["tasks"] for found in [explain(state, task, stalled, queued)] if found}


def request_order(request):
    number = (request.get("from_request") or request["id"])[1:]
    return request.get("queued_at") or request["at"], int(number) if number.isdigit() else 0


def queue_order(states):
    pending = [(state["build"], r) for state in states for r in state.get("requests", []) if waiting(r)]
    return sorted(pending, key=lambda item: (request_order(item[1])[0], item[0], request_order(item[1])[1]))


def find_request(state, request_id):
    for request in state.get("requests", []):
        if request["id"] == request_id:
            return request
    raise BuildStateError(f"unknown request {request_id!r} in build {state['build']!r}")


def needs_seal(request):
    return request["kind"] == "approve" or (request["kind"] == "queue" and request.get("mode") == "deploy")


def add_request(build, kind, task_id=None, by=None, comment=None, mode=None, destination=None, parent=None,
                sealer=None, stalled=None):
    if kind not in REQUEST_KINDS:
        raise BuildStateError(f"unknown request kind {kind!r}: use one of {', '.join(REQUEST_KINDS)}")
    if task_id is None and kind != "start":
        raise BuildStateError(f"a {kind} request needs --task")
    by = by or default_by()
    made = {}

    def change(state, at):
        if state.get("archived"):
            raise BuildStateError(f"build {build!r} is archived; restore it first")
        actions = available_actions(state, stalled)
        if task_id is None:
            allowed = actions["build"]
            where = f"build {build!r}"
        else:
            task = find_task(state, task_id)
            allowed = actions["tasks"][task_id]
            where = f"task {task_id!r} ({task['status']}{', no launch record' if not task.get('launch') else ''})"
        action = kind
        if kind == "queue":
            mode_now = queue_mode(task)
            if mode not in (None, mode_now):
                raise BuildStateError(f"task {task_id!r} queues as {mode_now}, not {mode}")
            action = "queue-deploy" if mode_now == "deploy" else "queue"
        if action not in allowed:
            raise BuildStateError(f"{action} does not apply to {where} now")
        target = (destination or task.get("destination") or "").strip() if action == "queue-deploy" else ""
        if action == "queue-deploy" and not target:
            raise BuildStateError(f"queue deploy of {task_id!r} needs a destination: the task has none, pass --destination")
        requests = state.setdefault("requests", [])
        request = {"id": f"q{len(requests) + 1}", "kind": kind, "task": task_id, "by": by, "at": at,
                   "state": "pending", "updated_at": at}
        if comment:
            request["comment"] = comment
        if parent:
            request.update(from_request=parent["id"], queued_at=parent.get("queued_at") or parent["at"])
        if task_id is not None and (stalled or {}).get(task_id):
            request["stalled"] = stalled[task_id]["reason"]
        if kind == "queue":
            request["mode"] = "deploy" if action == "queue-deploy" else "build"
        if action == "queue-deploy":
            request.update(destination=target, approved_by=by, approved_at=at)
        if sealer and needs_seal(request):
            request["seal"] = sealer(build, request)
        requests.append(request)
        made.update(request)
        entry = {"by": by, "event": "request", "task": task_id, "request": request["id"], "kind": kind}
        return entry, f"request {request['id']} {kind} {task_id or 'build'} pending"

    message = mutate(build, change)
    return message, made


def update_request(build, request_id, new_state, result=None, by=None, expect=None, extra=None):
    if new_state not in REQUEST_STATES:
        raise BuildStateError(f"unknown request state {new_state!r}: use one of {', '.join(REQUEST_STATES)}")
    by = by or default_by()
    with locked(build) as path:
        state = read_state(path, build)
        request = find_request(state, request_id)
        if expect is not None and request["state"] != expect:
            return None
        at = now_iso()
        previous = request["state"]
        request["state"] = new_state
        request["updated_at"] = at
        if result is not None:
            request["result"] = result
        request.update(extra or {})
        entry = {"by": by, "event": "request", "request": request_id, "task": request["task"],
                 "kind": request["kind"], "from": previous, "to": new_state}
        commit(path, state, at, entry)
        return dict(request)


def cancel_request(build, request_id, by=None):
    by = by or default_by()
    with locked(build) as path:
        state = read_state(path, build)
        request = find_request(state, request_id)
        if not waiting(request):
            raise BuildStateError(f"request {request_id} is a {request['state']} {request['kind']}; "
                                  "only a waiting start or queue can be cancelled")
    return update_request(build, request_id, "cancelled", f"cancelled by {by}", by, expect="pending")


def cmd_request(args):
    if args.kind == "approve" or (args.kind == "queue" and (args.mode == "deploy" or args.destination)):
        raise BuildStateError(f"only the build app can record the reviewer's approval; press {args.kind} on its page")
    message, _ = add_request(args.build, args.kind, args.task, args.by, args.comment, args.mode, args.destination)
    return message


def cmd_cancel(args):
    request = cancel_request(args.build, args.request, args.by)
    if request is None:
        raise BuildStateError(f"request {args.request} started before it could be cancelled")
    return f"ok {args.build}: request {request['id']} cancelled"


def cmd_resolve(args):
    request = update_request(args.build, args.request, args.state, args.result, args.by)
    return f"ok {args.build}: request {request['id']} {request['kind']} -> {request['state']}"


LOCAL_LINK_WARNING = ("warning: {url} is a local file. It opens on this machine through the build app, "
                      "but not from a phone or another computer. Publish the page and link that URL "
                      "to view it on a phone")


def is_local_link(url):
    return url.startswith(("file://", "/", "~/"))


def cmd_link(args):
    label = args.label or args.url
    if is_local_link(args.url):
        print(LOCAL_LINK_WARNING.format(url=args.url), file=sys.stderr)

    def change(state, at):
        task = find_task(state, args.task)
        task.setdefault("links", []).append({"label": label, "url": args.url})
        task["updated_at"] = at
        task["updated_by"] = args.by
        entry = {"by": args.by, "event": "link", "task": args.task, "label": label, "url": args.url}
        return entry, f"{args.task} linked {label}"

    return mutate(args.build, change)


ARCH_PART_STATUSES = ("new", "changed", "retired", "existing")
ARCH_STATION_WORDS = {"done": "built", "skipped": "skipped", "needs-you": "you", "running": "running", "failed": "failed",
                 "blocked": "blocked", "not-started": "todo"}
ARCH_URGENCY = ("you", "failed", "blocked", "running", "todo", "built", "skipped")
ARCH_MAX_ZONES = 12
ARCH_MAX_PARTS = 80
ARCH_MAX_CONNECTIONS = 200
ARCH_MAX_SOURCES = 12
ARCH_NAME_LIMIT = 120
ARCH_SHORT_LIMIT = 200
ARCH_LONG_LIMIT = 1_200
ARCH_NOTE_LIMIT = 400
ARCH_PART_TEXT = {"name": ARCH_NAME_LIMIT, "kind": 60, "what": ARCH_LONG_LIMIT, "delta": ARCH_LONG_LIMIT, "assumed": ARCH_LONG_LIMIT,
             "release": 40, "src": ARCH_SHORT_LIMIT}
ARCH_CONNECTION_TEXT = {"label": 60, "release": 40}
ARCH_PART_FIELDS = ("id", "zone", "status", "stations", *ARCH_PART_TEXT)
ARCH_CONNECTION_FIELDS = ("from", "to", "status", "station", *ARCH_CONNECTION_TEXT)
ARCH_ZONE_FIELDS = ("id", "name", "sub", "column", "row", "span", "width")
ARCH_TOP_FIELDS = ("baseline", "sources", "zones", "components", "connections")


def arch_fail(message):
    raise BuildStateError(message)


def arch_text(name, value, limit, required=False):
    if value is None:
        value = ""
    if not isinstance(value, str):
        arch_fail(f"{name} must be text")
    value = value.strip()
    if required and not value:
        arch_fail(f"{name} is required")
    if len(value) > limit:
        arch_fail(f"{name} is longer than {limit} characters")
    return value


def arch_identifier(kind, value):
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        arch_fail(f"bad {kind} id {value!r}: use 1 to 64 of a-z 0-9 -, starting with a letter or digit")
    return value


def arch_whole(name, value, low, high, default):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        arch_fail(f"{name} must be a whole number from {low} to {high}")
    return value


def arch_objects(name, value):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        arch_fail(f"{name} must be a list of objects")
    return value


def arch_unknown_keys(name, item, allowed):
    extra = sorted(set(item) - set(allowed))
    if extra:
        arch_fail(f"{name} has unknown field {', '.join(extra)}: use {', '.join(allowed)}")


def arch_station_list(state, name, value):
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        arch_fail(f"{name} stations must be a list of task ids")
    known = {task["id"] for task in state["tasks"]}
    missing = [v for v in value if v not in known]
    if missing:
        arch_fail(f"{name} names unknown station {', '.join(missing)}: pick tasks in build {state['build']!r}")
    return list(dict.fromkeys(value))


def arch_zone_of(raw, position):
    arch_unknown_keys("zone", raw, ARCH_ZONE_FIELDS)
    zone = {"id": arch_identifier("zone", raw.get("id")), "name": arch_text("zone name", raw.get("name"), ARCH_NAME_LIMIT, True)}
    sub = arch_text("zone sub", raw.get("sub"), ARCH_SHORT_LIMIT)
    if sub:
        zone["sub"] = sub
    zone["column"] = arch_whole("zone column", raw.get("column"), 1, ARCH_MAX_ZONES, position + 1)
    zone["row"] = arch_whole("zone row", raw.get("row"), 1, ARCH_MAX_ZONES, 1)
    zone["span"] = arch_whole("zone span", raw.get("span"), 1, ARCH_MAX_ZONES, 1)
    zone["width"] = arch_whole("zone width", raw.get("width"), 1, 4, 1)
    return zone


def arch_part_of(state, raw, zones):
    arch_unknown_keys("component", raw, ARCH_PART_FIELDS)
    part_id = arch_identifier("component", raw.get("id"))
    part = {"id": part_id, "zone": raw.get("zone")}
    if part["zone"] not in zones:
        arch_fail(f"component {part_id!r} is in unknown zone {part['zone']!r}: pick one of {', '.join(zones) or 'none yet'}")
    part["name"] = arch_text(f"component {part_id} name", raw.get("name"), ARCH_NAME_LIMIT, True)
    part["kind"] = arch_text(f"component {part_id} kind", raw.get("kind"), ARCH_PART_TEXT["kind"], True)
    status = raw.get("status", "existing")
    if status not in ARCH_PART_STATUSES:
        arch_fail(f"component {part_id!r} has unknown status {status!r}: use one of {', '.join(ARCH_PART_STATUSES)}")
    part["status"] = status
    for key in ("what", "delta", "assumed", "release", "src"):
        value = arch_text(f"component {part_id} {key}", raw.get(key), ARCH_PART_TEXT[key])
        if value:
            part[key] = value
    part["stations"] = arch_station_list(state, f"component {part_id}", raw.get("stations"))
    return part


def arch_connection_of(state, raw, parts):
    arch_unknown_keys("connection", raw, ARCH_CONNECTION_FIELDS)
    ends = {}
    for key in ("from", "to"):
        ends[key] = raw.get(key)
        if ends[key] not in parts:
            arch_fail(f"connection {key} {ends[key]!r} is not a component: pick one of {', '.join(sorted(parts)) or 'none yet'}")
    if ends["from"] == ends["to"]:
        arch_fail(f"connection from {ends['from']!r} to itself")
    connection = {**ends, "label": arch_text("connection label", raw.get("label"), ARCH_CONNECTION_TEXT["label"], True)}
    status = raw.get("status", "existing")
    if status not in ARCH_PART_STATUSES:
        arch_fail(f"connection {ends['from']} to {ends['to']} has unknown status {status!r}: "
             f"use one of {', '.join(ARCH_PART_STATUSES)}")
    connection["status"] = status
    station = raw.get("station")
    if station is not None:
        connection["station"] = arch_station_list(state, "connection", [station])[0]
    release = arch_text("connection release", raw.get("release"), ARCH_CONNECTION_TEXT["release"])
    if release:
        connection["release"] = release
    return connection


def arch_unique(kind, items, key):
    seen = set()
    for item in items:
        value = key(item)
        if value in seen:
            arch_fail(f"duplicate {kind} {value if isinstance(value, str) else ' to '.join(value)!r}")
        seen.add(value)


def arch_normalize(state, raw):
    if not isinstance(raw, dict):
        arch_fail("architecture must be an object")
    arch_unknown_keys("architecture", raw, ARCH_TOP_FIELDS)
    zone_rows = arch_objects("zones", raw.get("zones", []))
    part_rows = arch_objects("components", raw.get("components", []))
    connection_rows = arch_objects("connections", raw.get("connections", []))
    if len(zone_rows) > ARCH_MAX_ZONES or len(part_rows) > ARCH_MAX_PARTS or len(connection_rows) > ARCH_MAX_CONNECTIONS:
        arch_fail(f"architecture is limited to {ARCH_MAX_ZONES} zones, {ARCH_MAX_PARTS} components and {ARCH_MAX_CONNECTIONS} connections")
    zones = [arch_zone_of(row, i) for i, row in enumerate(zone_rows)]
    arch_unique("zone", zones, lambda z: z["id"])
    zone_ids = {z["id"]: z for z in zones}
    parts = [arch_part_of(state, row, zone_ids) for row in part_rows]
    arch_unique("component", parts, lambda p: p["id"])
    part_ids = {p["id"]: p for p in parts}
    connections = [arch_connection_of(state, row, part_ids) for row in connection_rows]
    arch_unique("connection", connections, lambda c: (c["from"], c["to"]))
    result = {"zones": zones, "components": parts, "connections": connections}
    baseline = arch_text("baseline", raw.get("baseline"), 40)
    if baseline:
        result["baseline"] = baseline
    sources = raw.get("sources") or []
    if not isinstance(sources, list) or len(sources) > ARCH_MAX_SOURCES:
        arch_fail(f"sources must be a list of at most {ARCH_MAX_SOURCES} lines")
    cleaned = [arch_text("source", s, ARCH_SHORT_LIMIT, True) for s in sources]
    if cleaned:
        result["sources"] = cleaned
    return result


def arch_working_copy(state):
    return copy.deepcopy(state.get("architecture") or {"zones": [], "components": [], "connections": []})


def arch_replace_by_id(rows, row, key):
    for index, existing in enumerate(rows):
        if key(existing) == key(row):
            rows[index] = row
            return
    rows.append(row)


def arch_merged(rows, match, fields):
    current = next((r for r in rows if match(r)), {})
    return {**current, **{k: v for k, v in fields.items() if v is not None}}


def arch_with_zone(state, fields):
    arch = arch_working_copy(state)
    row = arch_merged(arch["zones"], lambda z: z["id"] == fields.get("id"), fields)
    arch_replace_by_id(arch["zones"], row, lambda z: z["id"])
    return arch_normalize(state, arch)


def arch_with_component(state, fields):
    arch = arch_working_copy(state)
    row = arch_merged(arch["components"], lambda p: p["id"] == fields.get("id"), fields)
    arch_replace_by_id(arch["components"], row, lambda p: p["id"])
    return arch_normalize(state, arch)


def arch_with_connection(state, fields):
    arch = arch_working_copy(state)
    same = lambda c: (c["from"], c["to"]) == (fields.get("from"), fields.get("to"))
    row = arch_merged(arch["connections"], same, fields)
    arch_replace_by_id(arch["connections"], row, lambda c: (c["from"], c["to"]))
    return arch_normalize(state, arch)


def arch_without_component(state, part_id):
    arch = arch_working_copy(state)
    if part_id not in {p["id"] for p in arch["components"]}:
        arch_fail(f"unknown component {part_id!r}")
    arch["components"] = [p for p in arch["components"] if p["id"] != part_id]
    arch["connections"] = [c for c in arch["connections"] if part_id not in (c["from"], c["to"])]
    return arch_normalize(state, arch)


def arch_without_connection(state, source, target):
    arch = arch_working_copy(state)
    kept = [c for c in arch["connections"] if (c["from"], c["to"]) != (source, target)]
    if len(kept) == len(arch["connections"]):
        arch_fail(f"no connection from {source!r} to {target!r}")
    arch["connections"] = kept
    return arch_normalize(state, arch)


def arch_without_zone(state, zone_id):
    arch = arch_working_copy(state)
    if zone_id not in {z["id"] for z in arch["zones"]}:
        arch_fail(f"unknown zone {zone_id!r}")
    holders = [p["id"] for p in arch["components"] if p["zone"] == zone_id]
    if holders:
        arch_fail(f"zone {zone_id!r} still holds {', '.join(holders)}: remove or move them first")
    arch["zones"] = [z for z in arch["zones"] if z["id"] != zone_id]
    return arch_normalize(state, arch)


def arch_prune_station(state, task_id):
    arch = state.get("architecture")
    if not arch:
        return
    for part in arch["components"]:
        part["stations"] = [s for s in part.get("stations", []) if s != task_id]
    for connection in arch["connections"]:
        if connection.get("station") == task_id:
            del connection["station"]


def arch_line_numbers(state):
    ids = [p["id"] for p in state["phases"]]
    for task in state["tasks"]:
        if task["phase"] not in ids:
            ids.append(task["phase"])
    return {phase_id: index + 1 for index, phase_id in enumerate(ids)}


def arch_station_word(task):
    return ARCH_STATION_WORDS.get(task["status"], "todo")


def architecture_view(state):
    arch = state.get("architecture")
    if not arch:
        return None
    lines = arch_line_numbers(state)
    tasks = {task["id"]: task for task in state["tasks"]}

    def station(task_id):
        task = tasks[task_id]
        return {"id": task_id, "title": task["title"], "state": arch_station_word(task), "line": lines[task["phase"]],
                "note": (task.get("note") or "")[:ARCH_NOTE_LIMIT]}

    parts = []
    for part in arch["components"]:
        stations = [station(s) for s in part.get("stations", []) if s in tasks]
        words = [s["state"] for s in stations]
        parts.append({**part, "station_list": stations, "build": min(words, key=ARCH_URGENCY.index) if words else None,
                      "lines": sorted({s["line"] for s in stations})})
    connections = []
    for connection in arch["connections"]:
        task = tasks.get(connection.get("station"))
        connections.append({**connection, "line": lines[task["phase"]] if task else None,
                            "needs_you": bool(task and task["status"] == "needs-you")})
    counts = {status: sum(1 for p in parts if p["status"] == status) for status in ARCH_PART_STATUSES}
    counts["connections"] = sum(1 for c in connections if c["status"] != "existing")
    return {"baseline": arch.get("baseline", ""), "sources": arch.get("sources", []), "zones": arch["zones"],
            "components": parts, "connections": connections, "counts": counts,
            "needs_you": sum(1 for p in parts if p["build"] == "you")}


LINE_STATES = ("alert", "planned", "deployed", "built")
ALERT_CUES = ("stalled", "needs-you", "failed", "held", "blocked")
CHIP_LENGTH = 24
NO_REASON = "No reason recorded"
DECISION_REASON = "Waiting for your decision"


def task_parts(state, task_id):
    arch = state.get("architecture") or {}
    return [part["id"] for part in arch.get("components", []) if task_id in part.get("stations", [])]


def link_task_parts(state, task_id, part_ids):
    part_ids = list(dict.fromkeys(part_ids))
    arch = state.get("architecture")
    if not arch:
        if part_ids:
            raise BuildStateError(f"build {state['build']!r} has no architecture: add parts with arch-part first")
        return []
    known = [part["id"] for part in arch["components"]]
    missing = [ref for ref in part_ids if ref not in known]
    if missing:
        raise BuildStateError(f"unknown part {', '.join(missing)}: pick from {', '.join(known)}")
    for part in arch["components"]:
        stations = [s for s in part.get("stations", []) if s != task_id]
        if part["id"] in part_ids:
            stations.append(task_id)
        part["stations"] = stations
    return part_ids


def chip_name(title):
    words, out = re.split(r"[:(]", title)[0].split(), ""
    for word in words:
        if out and len(out) + len(word) + 1 > CHIP_LENGTH:
            break
        out = f"{out} {word}".strip()
    return out or title[:CHIP_LENGTH]


def first_sentence(text):
    text = re.sub(r"^result:\s*", "", (text or "").strip(), flags=re.I)
    sentence = re.split(r"(?<=[.!?])\s+(?=[A-Z(])", text, maxsplit=1)[0].strip()
    return sentence[:1].upper() + sentence[1:] if sentence else ""


def recorded_reason(task):
    return first_sentence((task.get("result") or {}).get("line") or task.get("note") or "")


def line_state(state, task, stalled=None):
    stalled = stalled or {}
    status = task["status"]
    if status == "running":
        return ("alert", "stalled") if task["id"] in stalled else ("planned", "running")
    if status in ("failed", "needs-you"):
        return "alert", status
    if status == "done":
        return ("deployed" if task.get("kind") in DEPLOY_KINDS else "built"), "done"
    if status == "skipped":
        return "built", "skipped"
    if held(task):
        return "alert", "held"
    if status == "blocked":
        return ("alert", "blocked") if recorded_reason(task) else ("planned", "blocked")
    if task.get("kind") == "decide" and after_done(state, task):
        return "alert", "needs-you"
    return "planned", "not-started"


def line_reason(task, cue, stalled=None):
    if cue == "stalled":
        reason = ((stalled or {}).get(task["id"]) or {}).get("reason") or "no live worker"
        return f"Stalled: {reason}"
    if cue == "held":
        return hold_text(task["hold"])
    if cue == "needs-you" and task["status"] != "needs-you":
        return DECISION_REASON
    return recorded_reason(task) or NO_REASON


def line_view(state, stalled=None, queued=None):
    queued = queued or {}
    tasks = ordered_tasks(state)
    unblocks = {}
    for task in tasks:
        for ref in task.get("after", []):
            unblocks.setdefault(ref, []).append(task["id"])
    steps = {}
    for task in tasks:
        kind, cue = line_state(state, task, stalled)
        steps[task["id"]] = {"state": kind, "cue": cue, "chip": chip_name(task["title"]),
                             "reason": line_reason(task, cue, stalled) if kind == "alert" else "",
                             "parts": task_parts(state, task["id"]), "unblocks": unblocks.get(task["id"], []),
                             "queued": queued.get(task["id"])}
    rank = {kind: index for index, kind in enumerate(LINE_STATES)}
    parts = {}
    for part in (state.get("architecture") or {}).get("components", []):
        on = sorted((s for s in part.get("stations", []) if s in steps), key=lambda s: rank[steps[s]["state"]])
        parts[part["id"]] = {"state": steps[on[0]]["state"] if on else None, "steps": on}
    order = [task["id"] for task in tasks]
    alerts = [task_id for task_id in order if steps[task_id]["state"] == "alert"]
    headers = view_headers(steps, parts if "architecture" in state else None)
    return {"steps": steps, "parts": parts, "order": order, "alerts": alerts, "counts": headers["process"]["counts"],
            "runs": runs_view(state), "headers": headers, "unlinked": [task_id for task_id in alerts if not steps[task_id]["parts"]] if parts else []}


def view_header(marks, noun):
    counts = {kind: marks.count(kind) for kind in LINE_STATES}
    return {"counts": counts, "total": len(marks), "noun": noun, "unmarked": marks.count(None),
            "text": f"{counts['built'] + counts['deployed']} of {len(marks)} {noun} built or deployed"}


def view_headers(steps, parts):
    return {"process": view_header([step["state"] for step in steps.values()], "stations"),
            "architecture": None if parts is None else view_header([part["state"] for part in parts.values()], "parts")}


PROBLEM = "problem"
WARNING = "warning"
FINISHED_STATES = ("built", "deployed")
CHANGED_PARTS = ("new", "changed", "retired")
OPEN_AFTER = ("not-started", "failed")
TOOL_NAME = "python3 -m build_control state"


def finding(level, check, message, fix):
    return {"level": level, "check": check, "message": message, "fix": fix}


def check_part_markers(state, line):
    build = state["build"]
    drawn = {part["id"]: {s["id"] for s in part["station_list"]} for part in (architecture_view(state) or {}).get("components", [])}
    found = []
    for task_id in line["order"]:
        step = line["steps"][task_id]
        if step["state"] not in FINISHED_STATES:
            continue
        for part_id in step["parts"]:
            info = line["parts"].get(part_id) or {"state": None, "steps": []}
            others = {line["steps"][other]["state"] for other in info["steps"] if other != task_id}
            if task_id not in info["steps"] or task_id not in drawn.get(part_id, set()):
                found.append(finding(PROBLEM, "part-marker", f"{task_id} names part {part_id}, but the architecture view does not list it on that part",
                                     f"{TOOL_NAME} edit {build} {task_id} --parts {','.join(step['parts'])}"))
            elif info["state"] != step["state"] and info["state"] not in others:
                found.append(finding(PROBLEM, "part-marker", f"{task_id} is {step['state']} and names part {part_id}, "
                                     f"but the part shows {info['state'] or 'no marker'}",
                                     f"compare line_view parts[{part_id!r}] with the stations on it; the marker rule has drifted"))
    return found


def check_part_links(state):
    arch = state.get("architecture")
    if not arch:
        return []
    build = state["build"]
    tasks = {task["id"] for task in state["tasks"]}
    found = []
    for part in arch["components"]:
        stations = part.get("stations", [])
        for missing in [s for s in stations if s not in tasks]:
            found.append(finding(PROBLEM, "part-station", f"part {part['id']} names station {missing}, which does not exist",
                                 f"{TOOL_NAME} arch-part {build} {part['id']} --stations {','.join(s for s in stations if s in tasks)}"))
        if part["status"] in CHANGED_PARTS and not any(s in tasks for s in stations):
            found.append(finding(PROBLEM, "part-unlinked", f"part {part['id']} is {part['status']} but no station builds it",
                                 f"{TOOL_NAME} edit {build} <station> --parts {part['id']}, or arch-part {build} {part['id']} --status existing"))
    for connection in arch["connections"]:
        station = connection.get("station")
        if station and station not in tasks:
            found.append(finding(PROBLEM, "part-station", f"connection {connection['from']} -> {connection['to']} names station {station}, which does not exist",
                                 f"{TOOL_NAME} arch-link {build} {connection['from']} {connection['to']} --station <station>"))
    return found


def check_not_on_map(state, line):
    if "architecture" not in state:
        return []
    return [finding(WARNING, "not-on-map", f"{task_id} is {line['steps'][task_id]['state']} but names no part, so it counts on Process only",
                    f"{TOOL_NAME} edit {state['build']} {task_id} --parts <part>")
            for task_id in line["order"] if line["steps"][task_id]["state"] in FINISHED_STATES and not line["steps"][task_id]["parts"]]


def check_counts(state, line, stalled=None):
    found = []
    headers = line["headers"]
    process = [line_state(state, task, stalled)[0] for task in state["tasks"]]
    expected = {"process": view_header(process, "stations")}
    if "architecture" in state:
        components = state["architecture"]["components"]
        expected["architecture"] = view_header([(line["parts"].get(p["id"]) or {}).get("state") for p in components], "parts")
    elif headers["architecture"] is not None:
        found.append(finding(PROBLEM, "counts", "the Architecture tab has counts but the build has no architecture",
                             "line_view must return headers.architecture = None without an architecture"))
    for tab, want in expected.items():
        have = headers.get(tab)
        if have != want:
            found.append(finding(PROBLEM, "counts", f"{tab} header says {have and have['counts']} of {have and have['total']}, "
                                 f"the {want['noun']} say {want['counts']} of {want['total']}",
                                 "the header must be built from view_headers in line_view, not counted again in the page"))
    return found


def after_cycle(state):
    after = {task["id"]: [ref for ref in task.get("after", [])] for task in state["tasks"]}
    seen, path = set(), []

    def visit(task_id):
        if task_id in path:
            return path[path.index(task_id):] + [task_id]
        if task_id in seen or task_id not in after:
            return None
        seen.add(task_id)
        path.append(task_id)
        for ref in after[task_id]:
            loop = visit(ref)
            if loop:
                return loop
        path.pop()
        return None

    for task_id in after:
        loop = visit(task_id)
        if loop:
            return loop
    return None


def check_dependencies(state):
    build = state["build"]
    tasks = {task["id"]: task for task in state["tasks"]}
    found = []
    for task in state["tasks"]:
        for ref in task.get("after", []):
            if ref not in tasks:
                found.append(finding(PROBLEM, "after-missing", f"{task['id']} waits on {ref}, which does not exist",
                                     f"{TOOL_NAME} add {build} {ref} --phase {task['phase']} --title ..., or drop it from {task['id']}'s after list"))
            elif task["status"] == "done" and tasks[ref]["status"] in OPEN_AFTER:
                found.append(finding(WARNING, "after-open", f"{task['id']} is done but waits on {ref}, which is {tasks[ref]['status']}",
                                     f"{TOOL_NAME} set {build} {ref} done|skipped, or move {task['id']} back"))
    loop = after_cycle(state)
    if loop:
        found.append(finding(PROBLEM, "after-cycle", f"tasks wait on each other in a loop: {' -> '.join(loop)}",
                             f"remove one of these after links in {build}"))
    return found


def parsed_time(value):
    try:
        return datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def now_line_at(state):
    for entry in reversed(state.get("history", [])):
        if "now" in entry:
            return parsed_time(entry.get("at")) if entry["now"] == state.get("now") else None
    return None


STATUS_EVENTS = ("set", "result", "launch", "exit")
RUNNING_QUIET = datetime.timedelta(hours=2)
NOW_GRACE = datetime.timedelta(minutes=10)
SHARED_ROOT_MARK = "/worktrees/"


def age_text(gap):
    minutes = max(0, int(gap.total_seconds() // 60))
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def newest_status_change(state):
    for entry in reversed(state.get("history", [])):
        if entry.get("event") in STATUS_EVENTS and entry.get("task") and entry.get("from") != entry.get("to"):
            at = parsed_time(entry.get("at"))
            if at:
                return at, entry["task"]
    return None


def check_stale(state):
    said = now_line_at(state) if state.get("now") else None
    newest = newest_status_change(state)
    if not said or not newest or newest[0] - said <= NOW_GRACE:
        return []
    at, task_id = newest
    return [finding(WARNING, "stale-now", f"the now line is {age_text(at - said)} older than the newest station update "
                                          f"({task_id} at {at.isoformat()})",
                    f"{TOOL_NAME} meta {state['build']} --now \"<where the build stands>\"")]


def launch_place(record):
    place = (record or {}).get("worktree") or (record or {}).get("cwd") or ""
    return place.rstrip("/") if SHARED_ROOT_MARK in place else None


def replacement(state, task, launches):
    since = parsed_time(task.get("status_at") or task.get("updated_at"))
    launch = task.get("launch") or {}
    name = launch.get("name")
    if not since:
        return None
    own = next((r for r in launches if name and r.get("name") == name), None)
    place = launch_place(launch) or launch_place(own)
    for record in sorted(launches, key=lambda r: r.get("started_at") or ""):
        started = parsed_time(record.get("started_at"))
        if not started or started <= since or record.get("name") in (None, name):
            continue
        if record.get("build") == state["build"] and record.get("station") == task["id"]:
            return record, "for the same station"
        if place and launch_place(record) == place:
            return record, f"in the same worktree {place}"
        if name and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", record.get("task") or ""):
            return record, f"with a brief that names {name}"
    return None


def check_workers(state, workers, clock=None):
    if not workers:
        return []
    live, launches = workers.get("live"), workers.get("launches") or []
    now = clock or datetime.datetime.now().astimezone()
    build = state["build"]
    found = []
    for task in state["tasks"]:
        name = (task.get("launch") or {}).get("name")
        if task["status"] == "running" and live is not None and (not name or name not in live):
            last = parsed_time(task.get("updated_at"))
            if last and now - last > RUNNING_QUIET:
                who = f"its worker {name} is gone" if name else "no worker is linked"
                found.append(finding(PROBLEM, "stale-running",
                                     f"{task['id']} is running with no update for {age_text(now - last)} and {who}",
                                     f"{TOOL_NAME} set {build} {task['id']} failed|done --note \"<what happened>\", "
                                     "or start the worker again from the build app"))
        if task["status"] == "needs-you":
            newer = replacement(state, task, launches)
            if newer:
                record, why = newer
                found.append(finding(PROBLEM, "replaced-ask",
                                     f"{task['id']} still waits on you, but worker {record['name']} started "
                                     f"{record.get('started_at')} {why}, after {name or 'the ask'} asked",
                                     f"{TOOL_NAME} set {build} {task['id']} failed|done|running --note \"<what is true now>\""))
    return found


def live_worker_names(names):
    live = set()
    for name in names:
        try:
            info = workers.backend().info(name)
        except (OSError, workers.Refused):
            return None
        if not info.get("error") and info.get("state") == "live":
            live.add(name)
    return live


def gather_workers(states=()):
    try:
        launches = [record for record in workers.backend().launch_records() if isinstance(record, dict)]
    except (OSError, workers.Refused):
        launches = []
    names = {record["name"] for record in launches if isinstance(record.get("name"), str)}
    names |= {(task.get("launch") or {}).get("name") for state in states for task in state["tasks"]} - {None}
    return {"live": live_worker_names(sorted(names)), "launches": launches}


def check_links(state):
    local = dict.fromkeys((task["id"], link.get("url", "")) for task in state["tasks"] for link in task.get("links", [])
                          if is_local_link(link.get("url", "")))
    return [finding(WARNING, "local-link", f"{task_id} links {url}, a local file that opens on this machine through the build app but not from a phone",
                    "publish the page and link that URL") for task_id, url in local]


def check_build(state, stalled=None, queued=None, workers=None, clock=None):
    line = line_view(state, stalled, queued)
    findings = (check_part_markers(state, line) + check_part_links(state) + check_counts(state, line, stalled)
                + check_dependencies(state) + check_not_on_map(state, line) + check_stale(state)
                + check_workers(state, workers, clock) + check_links(state))
    findings.sort(key=lambda f: f["level"] != PROBLEM)
    return {"build": state["build"], "problems": sum(1 for f in findings if f["level"] == PROBLEM),
            "warnings": sum(1 for f in findings if f["level"] == WARNING), "findings": findings, "headers": line["headers"]}


def check_lines(report):
    head = f"{report['build']}: {report['problems']} problems, {report['warnings']} warnings"
    return [head] + [f"  {f['level']} [{f['check']}] {f['message']}. fix: {f['fix']}" for f in report["findings"]]


def check_targets(args):
    if args.all:
        return sorted(path.stem for path in state_dir().glob("*.json") if ID_PATTERN.fullmatch(path.stem))
    if not args.build:
        raise BuildStateError("name a build or pass --all")
    return [args.build]


def cmd_check(args):
    lines, failed = [], False
    targets = check_targets(args)
    gathered = None
    if not args.no_workers:
        states = []
        for build in targets:
            with contextlib.suppress(BuildStateError):
                states.append(read_state(build_path(build), build))
        gathered = gather_workers(states)
        if gathered["live"] is None:
            print("note: the worker backend could not be read, so the dead-worker check was skipped", file=sys.stderr)
    for build in targets:
        try:
            state = read_state(build_path(build), build)
        except BuildStateError as exc:
            lines.append(f"{build}: 1 problems, 0 warnings")
            lines.append(f"  problem [unreadable] {exc}. fix: repair the JSON by hand")
            failed = True
            continue
        if args.all and state.get("archived"):
            continue
        report = check_build(state, workers=gathered)
        failed = failed or report["problems"] > 0
        lines.extend(check_lines(report))
    return "\n".join(lines), 1 if failed else 0


def stale_flags(gathered=None, clock=None):
    states = []
    for path in sorted(state_dir().glob("*.json")):
        if not ID_PATTERN.fullmatch(path.stem):
            continue
        try:
            state = read_state(path, path.stem)
        except BuildStateError:
            continue
        if not state.get("archived"):
            states.append(state)
    gathered = gather_workers(states) if gathered is None else gathered
    return [{**found, "build": state["build"]} for state in states
            for found in check_stale(state) + check_workers(state, gathered, clock)]


def architecture_change(build, make, event, message, by=None):
    by = by or default_by()

    def change(state, at):
        state["architecture"] = make(state)
        return {"by": by, "event": event}, message

    return mutate(build, change)


def set_architecture(build, raw, by=None):
    return architecture_change(build, lambda state: arch_normalize(state, raw), "architecture",
                               "architecture replaced", by)


def clear_architecture(build, by=None):
    def change(state, at):
        if "architecture" not in state:
            raise BuildStateError(f"build {build!r} has no architecture")
        del state["architecture"]
        return {"by": by or default_by(), "event": "architecture-clear"}, "architecture cleared"

    return mutate(build, change)


def read_architecture_input(source):
    try:
        raw = sys.stdin.read() if source == "-" else pathlib.Path(source).expanduser().read_text()
        return json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BuildStateError(f"cannot read architecture JSON from {source}: {exc}") from exc


def cmd_arch_set(args):
    return set_architecture(args.build, read_architecture_input(args.file), args.by)


def cmd_arch_clear(args):
    return clear_architecture(args.build, args.by)


def cmd_arch_show(args):
    state = read_state(build_path(args.build), args.build)
    if "architecture" not in state:
        raise BuildStateError(f"build {args.build!r} has no architecture")
    return json.dumps(state["architecture"], indent=2)


def csv_ids(value):
    return None if value is None else [part for part in (v.strip() for v in value.split(",")) if part]


def cmd_arch_zone(args):
    fields = {"id": args.id, "name": args.name, "sub": args.sub, "column": args.column, "row": args.row,
              "span": args.span, "width": args.width}
    return architecture_change(args.build, lambda state: arch_with_zone(state, fields), "architecture-zone",
                               f"zone {args.id}", args.by)


def cmd_arch_part(args):
    fields = {"id": args.id, "zone": args.zone, "name": args.name, "kind": args.kind, "status": args.status,
              "what": args.what, "delta": args.delta, "assumed": args.assumed, "release": args.release,
              "src": args.src, "stations": csv_ids(args.stations)}
    return architecture_change(args.build, lambda state: arch_with_component(state, fields),
                               "architecture-component", f"component {args.id}", args.by)


def cmd_arch_link(args):
    fields = {"from": args.source, "to": args.target, "label": args.label, "status": args.status,
              "station": args.station, "release": args.release}
    return architecture_change(args.build, lambda state: arch_with_connection(state, fields),
                               "architecture-connection", f"connection {args.source} to {args.target}", args.by)


def cmd_arch_rm(args):
    return architecture_change(args.build, lambda state: arch_without_component(state, args.id),
                               "architecture-remove", f"removed component {args.id}", args.by)


def cmd_arch_unlink(args):
    return architecture_change(args.build, lambda state: arch_without_connection(state, args.source, args.target),
                               "architecture-unlink", f"removed connection {args.source} to {args.target}", args.by)


def cmd_arch_rm_zone(args):
    return architecture_change(args.build, lambda state: arch_without_zone(state, args.id),
                               "architecture-remove-zone", f"removed zone {args.id}", args.by)


def board_column(state, task):
    requests = [r for r in state.get("requests", []) if r["task"] == task["id"]]
    if any(waiting(r) for r in requests):
        return "queued"
    status = task["status"]
    if status in STUCK:
        return "blocked"
    if status == "running" or any(r["state"] == "running" for r in requests):
        return "running"
    if queue_mode(task) == "deploy":
        return "deployed" if status == "done" else "planned"
    return "built" if status in FINISHED else "planned"


def ordered_tasks(state):
    ranks = phase_rank(state)
    by_phase = {}
    for task in state["tasks"]:
        by_phase.setdefault(task["phase"], []).append(task)
    result = []
    for phase_id in sorted(by_phase, key=lambda pid: ranks.get(pid, len(ranks))):
        pending = list(by_phase[phase_id])
        placed = set()
        local = {task["id"] for task in pending}
        while pending:
            ready = next(
                (t for t in pending if all(ref in placed or ref not in local for ref in t.get("after", []))),
                pending[0],
            )
            pending.remove(ready)
            placed.add(ready["id"])
            result.append(ready)
    return result


def render(state):
    lines = [f"{state['title']} ({state['build']}) r{state['revision']}, updated {state['updated_at']}"]
    if state.get("now"):
        lines.append(f"now: {state['now']}")
    if state.get("customer"):
        lines.append(f"customer: {state['customer']}")
    if state.get("goal"):
        lines.append(f"goal: {state['goal']}")
    if state.get("plan"):
        lines.append(f"plan: {state['plan']}")
    if state.get("archived"):
        lines.append("archived")
    titles = {phase["id"]: phase["title"] for phase in state["phases"]}
    current_phase = None
    for task in ordered_tasks(state):
        if task["phase"] != current_phase:
            current_phase = task["phase"]
            lines.append(f"{titles.get(current_phase, current_phase)}:")
        detail = [f"  [{task['status']}] {task['id']}: {task['title']}"]
        if task.get("owner"):
            detail.append(f"owner {task['owner']}")
        if task.get("after"):
            detail.append(f"after {', '.join(task['after'])}")
        detail.append(f"updated {task['updated_at']} by {task['updated_by']}")
        lines.append(" | ".join(detail))
        if task.get("note"):
            lines.append(f"    note: {task['note']}")
        for link in task.get("links", []):
            lines.append(f"    link: {link['label']} {link['url']}")
        for run in reversed(task.get("runs", [])):
            scores = " ".join(f"{key}={value}" for key, value in run.get("scores", {}).items())
            lines.append(f"    run: {run['label']} [{run['status']}] {run['at']}{' ' + scores if scores else ''}: {run['result']}")
        launch = task.get("launch")
        if launch:
            who = "infra" if launch["mode"] == "infra" else launch["customer"]
            lines.append(f"    launch: {who} worker {launch['name']} from {launch['task_file']} on {launch['billing']}")
    requests = state.get("requests", [])
    if requests:
        lines.append("requests:")
    for request in requests:
        line = f"  {request['id']} {request['kind']} {request['task'] or 'build'} [{request['state']}] by {request['by']}"
        if request.get("result"):
            line += f": {request['result']}"
        lines.append(line)
    return "\n".join(lines)


def cmd_show(args):
    path = build_path(args.build)
    state = read_state(path, args.build)
    if args.json:
        return json.dumps(state, indent=2)
    return render(state)


def parser():
    root = argparse.ArgumentParser(prog="build_control state", description="Track one build's tasks in a JSON file.")
    commands = root.add_subparsers(dest="command", required=True)

    def command(name, handler, help_text, writes=True):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("build")
        if writes:
            sub.add_argument("--by", default=default_by(), help="who made the change (default $BUILD_STATE_BY)")
        sub.set_defaults(handler=handler)
        return sub

    init = command("init", cmd_init, "create a build file")
    init.add_argument("--title", required=True)
    init.add_argument("--now", help="one line on where the build stands")
    init.add_argument("--customer", help=f"client key, or {INFRA}, for every worker in this build")
    init.add_argument("--plan", help="path or URL of the build's plan or diagram")
    init.add_argument("--goal", help="what the build is for")

    meta = command("meta", cmd_meta, "change the build's title, summary, customer or plan")
    meta.add_argument("--title")
    meta.add_argument("--now")
    meta.add_argument("--customer")
    meta.add_argument("--plan")
    meta.add_argument("--goal")

    command("archive", cmd_archive, "hide a build from the app; its file stays")
    command("restore", cmd_restore, "bring an archived build back")

    add = command("add", cmd_add, "add a task")
    add.add_argument("task")
    add.add_argument("--phase", required=True)
    add.add_argument("--phase-title", help="title for a new phase (default: the phase id)")
    add.add_argument("--title", required=True)
    add.add_argument("--after", action="append", default=[], help="task id this one waits on (repeatable)")
    add.add_argument("--owner")
    add.add_argument("--kind", help=f"what the task does: {', '.join(DEPLOY_KINDS)} get Queue deploy, "
                                    f"{', '.join(NEVER_QUEUE_KINDS)} never get a Queue button")
    add.add_argument("--destination", help="where a deploy task deploys to")
    add.add_argument("--description", help="what the task does, shown when its box is opened")
    add.add_argument("--fail", help="what happens when it fails, drawn as a side box")
    add.add_argument("--parts", help="comma-separated architecture part ids the task touches")
    add.add_argument("--fail-next", help=f"task id the failure goes back to, or {FAIL_END} to stop and report")

    edit = command("edit", cmd_edit, "change a task's kind, destination or the architecture parts it touches")
    edit.add_argument("task")
    edit.add_argument("--kind", help=f"{', '.join(DEPLOY_KINDS)} make a done task show as Deployed")
    edit.add_argument("--destination")
    edit.add_argument("--parts", help="comma-separated architecture part ids the task touches; empty string clears")

    set_ = command("set", cmd_set, "set a task's status")
    set_.add_argument("task")
    set_.add_argument("status", help=" | ".join(STATUSES))
    set_.add_argument("--note")
    set_.add_argument("--now", help="replace the build's one-line summary")

    run = command("run", cmd_run, "record one test or build run on a task; the page shows runs newest first")
    run.add_argument("task")
    run.add_argument("--status", required=True, choices=RUN_STATUSES)
    run.add_argument("--result", required=True, help="the run's result line")
    run.add_argument("--label", help="for example 'Run 7'; default is the next Run number in the build")
    run.add_argument("--scores", nargs="*", default=[], help="name=value pairs, for example practice=24/26 unseen=6/7 serious=0")
    run.add_argument("--at", help="when the run finished, ISO time; default now")

    link = command("link", cmd_link, "attach a link to a task")
    link.add_argument("task")
    link.add_argument("url")
    link.add_argument("--label")

    launch = command("launch", cmd_launch, "save how a task's worker starts")
    launch.add_argument("task")
    who = launch.add_mutually_exclusive_group(required=True)
    who.add_argument("--infra", action="store_true")
    who.add_argument("--customer")
    launch.add_argument("--name", required=True, help="worker name")
    launch.add_argument("--task-file", required=True, help="the worker's brief")
    launch.add_argument("--billing", choices=BILLINGS, default="api")
    launch.add_argument("--model")
    launch.add_argument("--effort")
    place = launch.add_mutually_exclusive_group()
    place.add_argument("--worktree", help="repo to add the worker's worktree in")
    place.add_argument("--cwd")

    hold = command("hold", cmd_hold, "hold a task for a reason other than a task it waits on")
    hold.add_argument("task")
    hold.add_argument("--reason", required=True, help="why it is held, shown on the map")
    hold.add_argument("--on", help="the shared resource it waits for, for example 'the staging browser'")

    release = command("release", cmd_release, "release a held task")
    release.add_argument("task")

    request = command("request", cmd_request, "ask the build runner to act")
    request.add_argument("kind", help=" | ".join(REQUEST_KINDS))
    request.add_argument("--task", help="task id (start without it starts every ready task)")
    request.add_argument("--comment", help="extra instructions for a queued task's brief")
    request.add_argument("--mode", choices=QUEUE_MODES, help="queue only: build, or deploy for a built change")
    request.add_argument("--destination", help="queue deploy only: where to deploy; this request is approval for it")

    cancel = command("cancel", cmd_cancel, "cancel a start or queue request that is still waiting")
    cancel.add_argument("request")

    resolve = command("resolve", cmd_resolve, "set a request's state")
    resolve.add_argument("request")
    resolve.add_argument("state", help=" | ".join(REQUEST_STATES))
    resolve.add_argument("--result")

    arch_set = command("arch-set", cmd_arch_set, "replace the build's architecture from a JSON file (- reads stdin)")
    arch_set.add_argument("--file", required=True)
    command("arch-show", cmd_arch_show, "print the build's architecture JSON", writes=False)
    command("arch-clear", cmd_arch_clear, "remove the build's architecture")

    zone = command("arch-zone", cmd_arch_zone, "add or change an architecture zone, drawn as one block of the system")
    zone.add_argument("id")
    zone.add_argument("--name")
    zone.add_argument("--sub", help="one line under the zone name")
    zone.add_argument("--column", type=int, help="grid column, default one per zone in order")
    zone.add_argument("--row", type=int, help="grid row, default 1")
    zone.add_argument("--span", type=int, help="rows the zone covers, default 1")
    zone.add_argument("--width", type=int, help="column weight 1 to 4, default 1")

    part = command("arch-part", cmd_arch_part, "add or change a component; only the fields you pass change")
    part.add_argument("id")
    part.add_argument("--zone")
    part.add_argument("--name")
    part.add_argument("--kind", help="what sort of part it is, for example Service or Channel")
    part.add_argument("--status", help=" | ".join(ARCH_PART_STATUSES))
    part.add_argument("--what", help="what the part does")
    part.add_argument("--delta", help="what this build changes about it")
    part.add_argument("--assumed", help="an ASSUMED note shown on the part")
    part.add_argument("--release", help="release label the part arrived in")
    part.add_argument("--src", help="where the part is defined")
    part.add_argument("--stations", help="comma-separated task ids that build it")

    link_ = command("arch-link", cmd_arch_link, "add or change a connection between two components")
    link_.add_argument("source")
    link_.add_argument("target")
    link_.add_argument("--label")
    link_.add_argument("--status", help=" | ".join(ARCH_PART_STATUSES))
    link_.add_argument("--station", help="task id that builds the connection, sets its line colour")
    link_.add_argument("--release")

    rm = command("arch-rm", cmd_arch_rm, "remove a component and its connections")
    rm.add_argument("id")
    unlink = command("arch-unlink", cmd_arch_unlink, "remove a connection")
    unlink.add_argument("source")
    unlink.add_argument("target")
    rm_zone = command("arch-rm-zone", cmd_arch_rm_zone, "remove an empty zone")
    rm_zone.add_argument("id")

    check = commands.add_parser("check", help="check that the Process and Architecture views agree; exits 1 on a problem")
    check.add_argument("build", nargs="?")
    check.add_argument("--all", action="store_true", help="check every build that is not archived")
    check.add_argument("--no-workers", action="store_true", help="skip the checks that read worker state and launch records")
    check.set_defaults(handler=cmd_check)

    show = command("show", cmd_show, "print the build", writes=False)
    show.add_argument("--json", action="store_true")
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        output = args.handler(args)
        text, code = output if isinstance(output, tuple) else (output, 0)
        print(text)
        return code
    except BuildStateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc.strerror or exc} ({exc.filename or state_dir()})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
