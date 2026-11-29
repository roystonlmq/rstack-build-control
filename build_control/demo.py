import argparse
import json

from . import state, workers

BUILD = "bluebird-bakery-site"
CLIENT = "demo-bakery"
BY = "demo"
WORKER = "demo-order-form"
SCREEN = "⏺ Building the order form\n⏺ Adding the pickup time picker\n"

TASKS = [
    ("menu-copy", "design", "Design", "Write the menu copy", {"description": "Write short descriptions for the 24 menu items."}),
    ("hero-photos", "design", "Design", "Pick the hero photos", {}),
    ("delivery-fee", "design", "Design", "Decide on the delivery fee",
     {"kind": "decide", "after": ["menu-copy"], "description": "Flat fee, free over a threshold, or pickup only."}),
    ("order-form", "build", "Build", "Build the order form", {"after": ["menu-copy"]}),
    ("payment-stub", "build", "Build", "Connect the test payment provider",
     {"after": ["menu-copy"], "fail": {"label": "Retry with the sandbox key", "next": "order-form"}}),
    ("confirmation-email", "build", "Build", "Draft the confirmation email", {"after": ["order-form"]}),
    ("staging-check", "launch", "Launch", "Check the staging site", {"after": ["order-form", "payment-stub"]}),
    ("go-live", "launch", "Launch", "Deploy to the production site",
     {"kind": "deploy", "destination": "bluebird-site production", "after": ["staging-check"]}),
    ("announce", "launch", "Launch", "Announce the launch to subscribers", {"kind": "message", "after": ["go-live"]}),
]


def seed():
    state.create_build(BUILD, "Bluebird Bakery online ordering", CLIENT,
                       "Let customers order bread and pastries for pickup from the bakery site.",
                       now="The order form is being built; the delivery fee still needs a decision.", by=BY)
    for task_id, phase, phase_title, title, extra in TASKS:
        state.add_task(BUILD, title, phase, task_id, phase_title, by=BY, **extra)
    state.set_task(BUILD, "menu-copy", "done", note="result: 24 menu items written", by=BY)
    state.add_links(BUILD, "menu-copy", [{"label": "Open PR #12", "url": "https://github.com/example-org/bluebird-site/pull/12"}], BY)
    state.set_task(BUILD, "hero-photos", "done", note="result: 6 photos shortlisted", by=BY)
    state.attach_worker(BUILD, "order-form", WORKER, BY)
    state.add_comment(BUILD, "order-form", "Keep the pickup picker to 15 minute slots.", BY)
    state.attach_worker(BUILD, "payment-stub", "demo-payment-stub", BY)
    state.set_task(BUILD, "payment-stub", "failed", note="failed: the sandbox rejected the test card", by=BY)
    state.hold_task(BUILD, "staging-check", "two checks tried to drive the same staging browser", "the staging browser", by=BY)
    folder = workers.workers_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{WORKER}.json").write_text(json.dumps({"state": "live", "status": {"state": "working", "msg": ""}}) + "\n")
    (folder / f"{WORKER}.last.txt").write_text(SCREEN)


def main(argv=None):
    argparse.ArgumentParser(prog="build_control demo", description="Seed one fictional example project.").parse_args(argv)
    try:
        seed()
    except state.BuildStateError as exc:
        print(f"demo project not seeded: {exc}")
        return 0
    print(f"seeded {BUILD} in {state.state_dir()}")
    return 0
