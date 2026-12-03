---
name: build-control
description: Track a multi-step build as a Line map, record each station's result, link the workers doing the work, and run the local control app. Use when an agent is asked to "track this build", "seed a project in build control", "record the result of this step", "link this worker to a station", "show the Line map", or "start the build app".
---

Build control keeps one JSON file per build, one station per task, and a local web app that draws the stations as a transit-style Line map. Agents write to the files through one CLI. People press buttons in the app.

Run everything from the repo root, or install the repo on `PYTHONPATH`. State lives in `$BUILD_STATE_DIR` (default `~/.rstack-build-control/builds`).

## Seed a project

1. Pick a build id: lowercase letters, digits and hyphens, up to 64 characters.
2. Create it. `--customer` names the client the build serves, or `infra` for internal work. One build serves one client, so two clients never share a worker's context.

```
python3 -m build_control state init <build> --title "<title>" --customer <client|infra> --goal "<what it is for>"
```

3. Add stations. A station is a task. Group them into lines with `--phase`; the first phase added is the first line. `--after` names a station that must finish first and can repeat.

```
python3 -m build_control state add <build> <task-id> --phase design --phase-title Design --title "<title>" --description "<what it does>" --after <other-task-id>
```

Task kinds change the buttons the app offers:
- `--kind deploy` with `--destination "<where>"` gets Queue deploy, which needs a sealed human approval.
- `--kind decide` is a decision the person makes with Approve.
- `--kind message` is never queued; a person sends it.
- Add `--fail "<what happens on failure>" --fail-next <task-id|end>` to draw the failure path.

Set `BUILD_STATE_BY=<your name>` so history shows who made each change.

## Work from the build

For a multi-step project, the build file is the shared record of the goal, where things stand and who does what. Agents read and update it, not their own notes.

- Find or seed the build before the first step, with its goal as the ultimate goal and one station per step.
- Read it with `python3 -m build_control state show <build>` at the start of a session and before answering a status question, and report status from it.
- Keep the now line current with `python3 -m build_control state meta <build> --now "<one line>"`.
- Give each worker its station: the build's goal and now line, the station's title and description, what it waits on and what it unblocks. Tell it to record progress, blockers and PRs on the station as it goes, and to add follow-up work it finds as new stations with `state add ... --after <station>`, not only in prose.

## Record station results

```
python3 -m build_control state set <build> <task-id> running --note "<one line>"
python3 -m build_control state set <build> <task-id> done --note "result: <what shipped>"
python3 -m build_control state link <build> <task-id> <url> --label "PR #12"
```

For a station that tests or reviews a pull request, link the PR and have its worker follow rstack's `pr-devspace-test` skill when it is installed, so every PR station runs the same test and close-out steps.

A link to a local file (`file://` or an absolute path) opens through the app on the same machine, from an allowlisted folder, and `state link` warns that a phone can't open it. For phone viewing, publish the page and link its URL.

Statuses: `not-started`, `running`, `done`, `failed`, `blocked`, `needs-you`, `skipped`. Use `needs-you` when a person must act. End a worker's final message with one of `result: <summary>`, `needs input: <question>` or `failed: <reason>`; the runner reads that marker from the worker's screen and records it: `result:` sets done, `needs input:` needs-you, `failed:` failed. A `result:` that says the bar was missed or the run was blocked counts as failed, and `status=done|failed|blocked|needs-you` in the line overrides the prefix. The runner also sets the build's now line from the last line; put `now: <one line>` on its own line just above the marker to word it yourself. Scores written as `name=value` in the line (for example `result: Run 8 practice=26/26 unseen=7/7, bar met`) add a run to the Process timeline. Record one by hand with `python3 -m build_control state run <build> <task-id> --status pass|fail|blocked --result "<line>" --scores name=value`.

Hold a station that waits on something other than a station, such as a shared browser or your own check, with `python3 -m build_control state hold <build> <task-id> --reason "<why>" [--on "<resource>"]`, and lift it with `state release <build> <task-id>`. The app shows the reason as the station's "Why isn't this running?" line.

Never mark an approval or a deploy approved from the CLI. Those requests are accepted only from the app, which seals them.

## Link workers

A worker is anything that does a station's work. Link one in the app with "Attach worker", or let the runner link a live worker whose launch record names the station. Workers are files in `$BUILD_CONTROL_WORKERS_DIR` (default `~/.rstack-build-control/workers`):

- `<name>.json`: `{"state": "live", "status": {"state": "working", "msg": ""}}`. Status states: `working`, `idle`, `done`, `blocked`, `error`.
- `<name>.last.txt`: the worker's latest screen or log, including the final marker line.
- `<name>.launch.json`: optional `{"name": "<name>", "task": "task <id> in <build>"}`, so the runner can match the worker to a station.

To let the app start and resume workers, set `BUILD_CONTROL_LAUNCH` and `BUILD_CONTROL_AWAIT` to command templates (see the README). To use another worker system, point `BUILD_CONTROL_BACKEND` at a module that exposes a backend; `examples/herdr_backend.py` is one.

## Draw the architecture

Give a build a map of the system it changes, drawn on the app's Architecture tab:

```
python3 -m build_control state arch-zone <build> <zone> --name "<name>" --column 2 --width 2
python3 -m build_control state arch-part <build> <part> --zone <zone> --kind Service --name "<name>" --status new --stations <task>,<task>
python3 -m build_control state arch-link <build> <from> <to> --label "<what flows>" --status new --station <task>
```

- Status is `new`, `changed`, `retired` or `existing`. Mark a part or connection `existing` unless this build adds, changes or retires it.
- `--stations` names the tasks that build a part. The tab numbers them by phase in the line's colour and shows Needs you from their live status, so never copy a station state into the architecture.
- `arch-part` and `arch-link` change only the fields passed. `arch-set --file <json>` replaces the whole map, `arch-show` prints it, and `arch-rm`, `arch-unlink`, `arch-rm-zone`, `arch-clear` remove. The JSON shape is in the README.

## Start the app

```
python3 -m build_control serve
```

To restart it, stop the `serve` process and run it again. The token in the build-control home is reused, so open browser tabs keep working.

It binds to `127.0.0.1` only, prints a URL with a token, and starts the runner that acts on button presses. Open the printed URL. Pass `--no-runner` to serve the page only. `python3 -m build_control demo` seeds a fictional example project to look at first.

## Check your work

- `python3 -m build_control state show <build>` prints the build as text. Add `--json` for the raw file.
- `python3 -m build_control state check <build>` (or `--all`) checks that the Process and Architecture views agree. It writes nothing, prints one line per finding with a `fix:` hint, and exits 1 on any problem. Problems: a built or deployed station whose part marker disagrees, a new, changed or retired part with no station, a station or `after` link naming a missing task, an `after` loop, and header counts that differ from the stations or parts. Warnings: a finished station with no part ("not on the map"), done before a task it waits on, a now line more than 10 minutes behind the newest status change, and local-file links. Worker checks add two problems: a running station with no update for over 2 hours and no live worker, and a needs-you station whose worker was replaced (`--no-workers` skips them). The app shows the same list as a banner on the project page. Fix only what the build's own notes prove, and leave the rest listed.
- Confirm each station you changed shows the status and link you meant.
- Run the tests with `python3 -m unittest discover -s tests -t .`.
