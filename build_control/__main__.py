import sys

from . import app, demo, runner, state

COMMANDS = {"serve": app.main, "state": state.main, "runner": runner.main, "demo": demo.main}
USAGE = "usage: python3 -m build_control {serve|state|runner|demo} [options]"


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in COMMANDS:
        print(USAGE, file=sys.stderr)
        return 2
    return COMMANDS[argv[0]](argv[1:])


if __name__ == "__main__":
    sys.exit(main())
