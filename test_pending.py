"""Keys added while refreshes run must not get lost. Run: python3 test_pending.py"""
import tempfile
import threading

import agentsecrets_gui as gui

with tempfile.TemporaryDirectory() as d:
    gui.DATA_DIR = d
    gui.list_secrets = lambda project: [{"key": "SET", "development": True, "staging": False, "production": False}]
    keys = ["KEY_%d" % i for i in range(60)]
    jobs = [threading.Thread(target=gui.add_pending, args=("p", [k])) for k in keys]
    jobs += [threading.Thread(target=gui.add_pending, args=("p", ["SET"])) for _ in keys]
    jobs += [threading.Thread(target=gui.secrets_with_pending, args=("p",)) for _ in keys]
    for j in jobs:
        j.start()
    for j in jobs:
        j.join()
    assert {s["key"] for s in gui.secrets_with_pending("p")} == set(keys) | {"SET"}
print("ok")
