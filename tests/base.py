import os
import tempfile
import unittest

from build_control import state, workers


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        saved = {key: os.environ.get(key) for key in (
            workers.HOME_ENV, workers.WORKERS_ENV, workers.LAUNCH_ENV, workers.AWAIT_ENV, workers.BACKEND_ENV,
            "BUILD_STATE_DIR", "BUILD_APP_TOKEN_FILE", "BUILD_CONTROL_CLIENTS")}
        self.addCleanup(self.restore, saved)
        for key in saved:
            os.environ.pop(key, None)
        os.environ[workers.HOME_ENV] = self.tmp.name
        workers.use(None)

    def restore(self, saved):
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        workers.use(None)

    def seed_build(self, build="shop", customer="client-a"):
        state.create_build(build, "Shop", customer, "Sell things", by="test")
        state.add_task(build, "Write the report", "one", "report", "One", by="test")
        state.add_task(build, "Review the report", "one", "review", "One", after=["report"], by="test")
        return build
