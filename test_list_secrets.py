"""Keys in the keychain must stay listed when the cloud is down. Run: python3 test_list_secrets.py"""
import agentsecrets_gui as gui

EMPTY = "! No secrets found in any environment."
LOCAL = "│ Key │ DEV │ STAGING │ PROD │\n│ A │ * │ - │ - │"
CLOUD = "│ Key │ DEV │ STAGING │ PROD │\n│ A │ - │ - │ * │\n│ B │ * │ - │ - │"


def listing(cloud, local):
    def run_cli(args, **kw):
        out = cloud if "--remote" in args else local
        if isinstance(out, Exception):
            raise out
        return out
    gui.project_dir = lambda project: "/"
    gui.run_cli = run_cli
    return {s["key"]: [e for e in gui.ENVS if s[e]] for s in gui.list_secrets("p")}


assert listing((0, EMPTY), (0, LOCAL)) == {"A": ["development"]}
assert listing(gui.CLIError("timed out"), (0, LOCAL)) == {"A": ["development"]}
assert listing((0, CLOUD), (0, LOCAL)) == {"A": ["development", "production"], "B": ["development"]}
assert listing((0, CLOUD), (1, "keychain-auth denied")) == {"A": ["production"], "B": ["development"]}
assert listing((0, EMPTY), (0, "! No secrets found locally in any environment.")) == {}
for broken in (((1, "x denied"), (0, EMPTY)), ((0, EMPTY), (1, "x denied"))):
    try:
        listing(*broken)
        raise SystemExit("a failure with no keys must be reported")
    except gui.CLIError:
        pass
page = "x Failed to list projects: status 503: <!DOCTYPE html>\n<html><title>Service Suspended</title><body>x</body>\n</html>"
assert gui.clean(page) == "x Failed to list projects: status 503: Service Suspended"
assert gui.clean("a <!doctype html><html>cut off").strip() == "a"
print("ok")
