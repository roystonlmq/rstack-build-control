from build_control.workers import FileBackend


class StubBackend(FileBackend):
    name = "stub"


BACKEND = StubBackend
