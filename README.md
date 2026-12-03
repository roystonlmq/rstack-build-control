# rstack-build-control

A local control app for multi-step builds, drawn as a transit-style Line map. Each build is a JSON file. Each task is a station on a line. Agents record results with one CLI. You watch, approve and restart from a web page. It is part of the rstack toolkit and ships with an rstack skill that tells an agent how to use it.

![The Process view for the demo project](docs/line-map.png)

The screenshot is the bundled fictional demo project. The strip under the header counts steps that are failed or stalled, planned, built and deployed, and What needs me steps through the stuck ones. Process shows lines (phases) of stations (tasks). Architecture shows the parts of the system the build changes.

## What it does

- Tracks builds as plain JSON files, with locking, history and a trash you can restore from.
- Draws stations by status: built, running, stalled, failed, waiting on an approval.
- Explains every station that isn't running: what it waits on, that item's own status, the first item in the chain that needs action, and what unblocks it. The Waiting column groups stations by that root, and selecting a station on the map highlights its chain.
- Lets people press Start, Queue, Resume, Restart and Approve. A runner acts on those requests.
- Seals approvals and deploy requests. The app signs them with a key that exists only in the running server, so an agent cannot approve its own work from the CLI.
- Reads each linked worker's screen, finds its final `result:`, `needs input:` or `failed:` line, and records it on the station.
- Binds to `127.0.0.1` only, checks the Host and Origin headers, and needs a token for every API call.

Python 3.10 or newer. No dependencies beyond the standard library.

## Run it

```
git clone https://github.com/roystonlmq/rstack-build-control
cd rstack-build-control
python3 -m build_control demo
python3 -m build_control serve
```

`serve` prints a URL like `http://127.0.0.1:8765/#token=...`. Open it. The first visit stores the token in your browser. Pass `--port` to change the port and `--no-runner` to serve the page only.

Everything lives under `~/.rstack-build-control` unless you move it:

| Variable | Default | Meaning |
|---|---|---|
| `BUILD_CONTROL_HOME` | `~/.rstack-build-control` | Root for builds, workers and the token |
| `BUILD_STATE_DIR` | `$BUILD_CONTROL_HOME/builds` | Build files |
| `BUILD_CONTROL_WORKERS_DIR` | `$BUILD_CONTROL_HOME/workers` | Worker files |
| `BUILD_APP_TOKEN_FILE` | `$BUILD_CONTROL_HOME/token` | App token, created with mode 600 |
| `BUILD_CONTROL_CLIENTS` | `$BUILD_CONTROL_HOME/clients.json` | Optional client picker list: `{"clients": [{"key": "acme", "label": "Acme"}]}` |
| `BUILD_APP_USER` | your login name | Name recorded on changes made in the app |
| `BUILD_STATE_BY` | `unknown` | Name recorded on changes made from the CLI |

## The CLI

```
python3 -m build_control state init my-build --title "My build" --customer infra
python3 -m build_control state add my-build design --phase plan --phase-title Plan --title "Draft the design"
python3 -m build_control state set my-build design done --note "result: draft written"
python3 -m build_control state link my-build design https://github.com/example-org/repo/pull/1 --label "PR #1"
python3 -m build_control state hold my-build design --reason "another check is using the browser" --on "the staging browser"
python3 -m build_control state release my-build design
python3 -m build_control state show my-build
python3 -m build_control state check my-build
python3 -m build_control state run my-build design --status pass --result "bar met" --scores practice=26/26 unseen=7/7
python3 -m build_control state edit my-build design --kind deploy --parts orders,menu
```

`edit <build> <task> [--kind K] [--destination D] [--parts a,b]` changes those fields on an existing task. An empty value clears it. `add` also takes `--parts`. Parts are architecture component ids: the task is written into each named component's `stations` list and removed from the others, so `stations` stays the one record of which steps touch which part. An unknown part, or a build with no architecture, is refused.

`run <build> <task> --status pass|fail|blocked --result TEXT [--label "Run 7"] [--scores practice=24/26 unseen=6/7 serious=0] [--at ISO]` appends a dated run record to the task's `runs`. The label defaults to the next `Run N` in the build; the same label on the same task replaces the record. Scores are `name=value` with a value like `24/26`, `6` or `90%`. `line_view` serves every run in the build as `runs`, newest first, and the Process view draws them as a timeline above the lines with the latest on top and any running station above that; a station's panel lists its own runs.

A hold stops a station for a reason that isn't another station, such as a shared resource. A held station can't start or queue, a start request already waiting stays queued until the hold is released, and the map shows it as Held.

`--customer` is the client key a build serves, or `infra` for internal work. A build serves one client, so two clients never share a worker's context.

## Process and Architecture views

A project page has two views of one build, Process and Architecture, switched by one toggle. Every step and part takes one of four states, drawn by shape so they read without colour:

| State | Mark | Comes from |
|---|---|---|
| Failed or stalled | red triangle | failed, needs-you, a running step whose worker stalled, held, blocked with a recorded reason, or a decide step whose `after` tasks are done |
| Planned | ring (spinning while running) | not started, running, or blocked with no reason |
| Built | ticked circle | done or skipped |
| Deployed | arrow square | done with kind `deploy`, `promote`, `release` or `rollout`. The title is never read for this |

`state.line_view` computes these states once, and `GET /api/build` serves them as `line`.

- Hold and blocked-with-a-reason count as Failed or stalled, because both need a person.
- Deployed comes only from the step kind. Set it with `edit <build> <task> --kind deploy`.
- A stuck step should name the parts it touches. With none linked, the step panel shows a "No parts linked" nudge and the stuck reason appears on the Process view only. Status changes are never blocked for a missing link.
- Architecture connections stay hidden until a part is tapped.

Process lists each phase as a line of stations. Runs of 3 or more built stations fold into one row, stuck stations show their reason in red, and there are no dependency lines: Waits on, Unblocks and Parts it changes sit in the tap detail, and each link there leaves a Back trail. Architecture draws zones and parts with frames for new, changed, existing and retired, each part named with chips for its steps (+N beyond two). A strip under the header counts the four states. A count filters both views when tapped, and the strip folds to one line. What needs me steps through every stuck item in turn. The detail opens as a side panel on a laptop and a bottom sheet on a phone.

Deep links: `#/p/<build>`, `#/p/<build>/process`, `#/p/<build>/arch`, then `/step/<task>` or `/part/<component>`, for example `#/p/my-build/arch/step/design`. The older `#/p/<build>/t/<task>` still opens the step in the last view used.

## Check that the views agree

`python3 -m build_control state check <build>` (or `--all`) reads the build JSON and writes nothing. It prints `<build>: N problems, M warnings`, then one line per finding with a `fix:` hint, and exits 1 when any build has a problem. `--all` skips archived builds.

- Problems: a built or deployed station whose part marker on the Architecture view disagrees with `line_view` (the function the page draws with); a `new`, `changed` or `retired` part no station builds; a part or connection naming a station that does not exist; a Process or Architecture header count that differs from its stations or parts; an `after` that names no task, or a loop of `after` links.
- Warnings: a built or deployed station that names no part ("not on the map", so the two views' counts reconcile); a done station waiting on a not-started or failed one; a now line more than 10 minutes older than the newest station status change (`stale-now`, dated from the history entry that set it); a `file://` or bare local path link.
- Worker problems, from the worker backend and launch records: a running station with no update for over 2 hours whose worker is not live (`stale-running`), and a needs-you station whose worker was replaced by a later launch on the same station, in the same worktree, or with a brief naming the old worker (`replaced-ask`). `--no-workers` skips them, and an unreadable backend skips the dead-worker check with a note on stderr. The app runs the same checks from its own worker probes.
- The page shows the same list as a banner above the counts, from the same `check_build` call.
- The Process header counts stations and the Architecture header counts parts, with the parts no station touches listed as "not changed by this build". Both come from `line_view`'s `headers`.
- Appending `&to=/p/<build>/arch` (or `/process`) to the printed URL opens that view after the token is stored.

## Architecture tab

A build can carry a map of the system it changes, drawn on the app's Architecture view as a network of zones, components and connections. Each component names the stations that build it, so its disc shows their live status and line colour.

```
python3 -m build_control state arch-zone my-build site --name "Web site" --width 2
python3 -m build_control state arch-part my-build orders --zone site --kind Service --name "Order form" --status new --stations design
python3 -m build_control state arch-link my-build menu orders --label "orders" --status new --station design
python3 -m build_control state arch-set my-build --file architecture.json
python3 -m build_control state arch-show my-build
```

- Status is `new`, `changed`, `retired` or `existing` (the default). Mark a part `existing` unless this build adds, changes or retires it.
- `arch-part` and `arch-link` change only the fields you pass. `arch-rm`, `arch-unlink`, `arch-rm-zone` and `arch-clear` remove.
- A write that names an unknown zone, component or station is refused and leaves the file unchanged. Deleting a station removes it from the architecture.
- JSON shape: `{"baseline", "sources": [...], "zones": [{"id", "name", "sub", "column", "row", "span", "width"}], "components": [{"id", "zone", "kind", "name", "status", "what", "delta", "assumed", "release", "src", "stations"}], "connections": [{"from", "to", "label", "status", "station", "release"}]}`. Zones default to one column each, in order. `width` 2 gives a zone two columns of parts.
- The app serves it as `architecture` in `GET /api/build` and replaces it with `POST /api/project/architecture {"build", "architecture"}` (`null` clears it).

## Workers

A worker is whatever does a station's work. The default backend reads plain files in the workers directory, so any agent or script can be a worker:

- `<name>.json`: `{"state": "live", "status": {"state": "working", "msg": ""}}`
- `<name>.last.txt`: the latest screen or log, ending with a `result:`, `needs input:` or `failed:` line
- `<name>.launch.json`: optional `{"name": "<name>", "task": "task <id> in <build>"}`, so the runner can match a live worker to a station

To let the app start and resume workers, give it command templates:

```
export BUILD_CONTROL_LAUNCH='my-launcher {client} {name} --task-file {task_file} --model {model} --cwd {cwd}'
export BUILD_CONTROL_AWAIT='my-waiter {name}'
```

Fields are `{client}` (`--infra` for internal work), `{name}`, `{task_file}`, `{billing}`, `{model}`, `{effort}`, `{cwd}` and `{worktree}`. A token that is only a field is dropped when the field is empty. The launcher must start a worker and exit when it finishes. The runner reads the exit code (0 done, 3 blocked, anything else failed) and the last marker line in the launcher's log. The waiter does the same for an already-running worker. Without a launcher, Start and Restart fail with a message that names the missing setting. Everything else still works.

Every brief the runner writes starts from the build file: the build title, goal and now line, the station's title, description, note and comments, what it waits on (with status) and what it unblocks. It then lists the exact `set`, `link`, `add` and `show` commands for that station. `add` is for follow-up stations the worker finds, placed after its own station.

When a worker finishes, its last marker line sets the station: `result:` sets done, `needs input:` needs-you and `failed:` failed, with the line as the note and any PR in it linked. Terminal drawing characters are stripped from the line. A `status=done|pass|failed|fail|blocked|needs-you` token in the line overrides the prefix, and a `result:` that says the bar was missed, did not meet the bar, or the run was blocked counts as failed. The runner sets the build's now line to `<DD/MM HH:MM>: <station title> <status> (<worker>). <line>`, or to the text of a `now: <text>` line just above the marker. When the line carries `name=value` scores such as `practice=26/26`, it also records a run, labelled from `Run N` in the line or the next number. A launch sets the now line to `<worker> started on <station title>`, and a launcher that exits with no marker sets the station from its exit code with the same now line. A done station of kind deploy with a destination notes `deployed to <destination>: <line>`.

To drive another worker system, set `BUILD_CONTROL_BACKEND` to `module` or `module:Name`. The module needs a class or instance that subclasses `build_control.workers.FileBackend`. `examples/herdr_backend.py` is an optional adapter for the [Herdr](https://herdr.dev) `hc` terminal CLI. Run it with `PYTHONPATH=. BUILD_CONTROL_BACKEND=examples.herdr_backend`. It has not been tested against a live Herdr install.

## The rstack skill

`skills/build-control/SKILL.md` tells an agent how to seed a project, record station results, link workers and start the app. Copy the `build-control` folder into your rstack plugin's `skills/` directory, or into `~/.claude/skills/`.

## Tests

```
python3 -m unittest discover -s tests -t .
```

The suite covers the state engine, the runner against a stub launcher, the backend adapter, the HTTP API with its token and host checks, and the demo project.

## Limits

- Local, single-user tool. The token and loopback binding are the only access control.
- File locking uses `fcntl`, so it runs on macOS and Linux, not Windows.

## Licence

MIT.
