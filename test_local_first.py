"""Saves go to the keychain first and are pushed until the cloud has them. Run: python3 test_local_first.py"""
import tempfile

import agentsecrets_gui as gui

calls, cloud = [], {"up": False, "expired": False, "too_large": False}


def run_cli(args, server=None, env_name=None, **kw):
    if args[:2] == ["server", "status"]:
        return (0 if cloud["up"] else 1), ""
    where = {None: "cloud", gui.LOCAL_STORE: "local", gui.LOCAL_STORE_OFFLINE: "offline"}[server]
    calls.append(("push" if args[0] == "env" else "set", where))
    if where == "local" and cloud["expired"]:
        return 1, "x session refresh failed"
    if where == "local" and cloud["too_large"]:
        return 0, "Warning: could not store secrets in OS keychain"
    if args[0] == "env" and cloud.get("during_push"):
        cloud.pop("during_push")()
    return cloud.pop("push_code", 0) if args[0] == "env" else 0, ""


def save(env="development", pw=""):
    calls.clear()
    gui.save_secrets("p", {"A": "1"}, env, pw)
    return calls[:]


with tempfile.TemporaryDirectory() as d:
    gui.DATA_DIR, gui.run_cli = d, run_cli
    gui.project_dir, gui.CLI = (lambda project: "/"), "/cli"
    queued = lambda: sorted(gui.load_unpushed().get("p", {}))

    assert save() == [("set", "local")] and queued() == ["A|development"]
    gui.push_unpushed()  # cloud down: stays queued
    assert queued() == ["A|development"] and "saved on this Mac" in gui.PUSH["error"]
    cloud["expired"] = True
    assert save() == [("set", "local"), ("set", "offline")]
    cloud.update(expired=False, up=True, during_push=save)  # saved again while pushing: push that too
    gui.push_unpushed()
    assert queued() == ["A|development"]
    gui.push_unpushed()
    assert queued() == [] and gui.PUSH["error"] == ""

    cloud["expired"] = True
    assert save() == [("set", "local"), ("set", "cloud")] and queued() == []
    cloud.update(expired=False, too_large=True)
    assert save() == [("set", "local"), ("set", "cloud")] and queued() == []
    cloud["too_large"] = False

    save("all", "pw")
    gui.PUSH["password"] = ""  # as after a restart
    gui.push_unpushed()
    assert queued() == ["A|production"] and "production" in gui.PUSH["error"]
    gui.PUSH["password"] = "pw"
    cloud["push_code"] = 1
    gui.push_unpushed()  # refused: stays queued
    assert queued() == ["A|production"]
    cloud["push_code"] = 3  # deleted from the keychain
    gui.push_unpushed()
    assert queued() == []
print("ok")
