"""The main process owns one customer runtime shared by webhooks, routes and workers."""

_runtime = None


def install(runtime):
    global _runtime
    _runtime = runtime


def current():
    return _runtime
