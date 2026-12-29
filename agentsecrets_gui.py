#!/usr/bin/env python3
"""AgentSecrets Manager — a tiny local GUI for the `agentsecrets` CLI.

Every action runs the official, installed `agentsecrets` binary, so auth,
encryption and the macOS keychain are handled exactly as in the terminal.
The CLI's interactive prompts are answered through a pseudo-terminal.

Hosts added in the UI work the same way: the CLI runs on that machine over
`ssh -tt`, so its keychain and login stay there. Nothing is installed remotely.

Only the Python standard library is used. Run:  python3 agentsecrets_gui.py
"""

import codecs
import contextlib
import errno
import fcntl
import hmac
import json
import os
import pty
import re
import secrets as pysecrets
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
UI_FILE = os.path.join(HERE, "ui.html")
DATA_DIR = os.path.expanduser("~/Library/Application Support/AgentSecretsManager")
PROJECTS_DIR = os.path.join(DATA_DIR, "projects")
ENVS = ["development", "staging", "production"]
HOSTS_FILE = os.path.join(DATA_DIR, "hosts.json")
REMOTE_PROJECTS_DIR = ".local/share/agentsecrets-manager/projects"  # under the remote home
PORT = int(os.environ.get("AGENTSECRETS_GUI_PORT", "8787"))
TOKEN = pysecrets.token_urlsafe(24)

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[()][A-Z0-9]|\x1b[=>]")
SPINNER = re.compile(r"^[\s⣾⣽⣻⢿⡿⣟⣯⣷⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]*$")
PASSWORD_PROMPT = r"Enter your AgentSecrets password"

# Changes run one at a time (the CLI shares global config and keychain state);
# read-only commands run in parallel.
CLI_LOCK = threading.Lock()
READ_ONLY = [c.split() for c in ("status", "workspace list", "project list", "secrets list",
                                  "workspace allowlist list", "workspace allowlist logs", "server status")]


def is_read_only(args):
    return any(list(args[:len(c)]) == c for c in READ_ONLY)


class CLIError(Exception):
    pass


def find_cli():
    path = shutil.which("agentsecrets")
    for p in (path, "/opt/homebrew/bin/agentsecrets", "/usr/local/bin/agentsecrets"):
        if p and os.path.exists(p):
            return p
    return None


CLI = find_cli()


# ---------- ssh hosts ----------
# A request's target is set per thread: None is this Mac, otherwise an ssh
# destination from hosts.json. Connections come from the user's own ssh setup.

SSH = "/usr/bin/ssh"
SSH_DEST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(@[A-Za-z0-9_][A-Za-z0-9._:-]*)?$")
SSH_LOCK = threading.Lock()
TARGET = threading.local()
REMOTE_INFO = {}  # host -> {"home": ..., "cli": ...}
REMOTE_CLI_PATHS = ("/home/linuxbrew/.linuxbrew/bin/agentsecrets", "$HOME/.linuxbrew/bin/agentsecrets",
                    "/opt/homebrew/bin/agentsecrets", "/usr/local/bin/agentsecrets",
                    "$HOME/.local/bin/agentsecrets")


def current_host():
    return getattr(TARGET, "host", None)


def load_hosts():
    data = _read_json(HOSTS_FILE)
    return {"hosts": data.get("hosts", []), "active": data.get("active")}


def save_hosts(data):
    fd = os.open(HOSTS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)


def ssh_base(master="no"):
    # BatchMode: there is no terminal here to answer a passphrase or host-key prompt.
    os.makedirs(os.path.expanduser("~/.ssh"), mode=0o700, exist_ok=True)
    return [SSH, "-e", "none", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=15", "-o", "ControlMaster=" + master,
            "-o", "ControlPath=" + os.path.expanduser("~/.ssh/agentsecrets-%C")]


def ensure_master(host):
    """Keep one shared connection open, so each CLI call skips the ssh handshake.

    It is started on its own: a master forked from a CLI call would hold that
    call's pty open, and the call would never see end of output."""
    with SSH_LOCK:
        if subprocess.call(ssh_base() + ["-O", "check", host], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
            return
        with tempfile.TemporaryFile() as err:
            code = subprocess.call(ssh_base("yes") + ["-o", "ControlPersist=600", "-fN", host],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
            err.seek(0)
            detail = err.read().decode("utf-8", "replace").strip()
        if code != 0:
            raise CLIError("Can't connect to %s over ssh. Run `ssh %s` once in Terminal to check that "
                           "key login works.\n\n%s" % (host, host, detail))


def remote_sh(script, host=None):
    """Run a short shell script on the host (no pty); returns its stdout."""
    host = host or current_host()
    ensure_master(host)
    r = subprocess.run(ssh_base() + [host, script], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=30)
    if r.returncode == 255:
        raise CLIError("Lost the ssh connection to %s.\n\n%s" % (host, r.stderr.strip()))
    return r.stdout


def remote_info(host):
    if host not in REMOTE_INFO:
        # Non-interactive ssh skips .bashrc, so Linuxbrew is often not on PATH.
        paths = " ".join('"%s"' % p for p in REMOTE_CLI_PATHS)
        out = remote_sh('echo "$HOME"; for p in "$(command -v agentsecrets)" %s; do '
                        'if [ -x "$p" ]; then echo "$p"; break; fi; done' % paths, host).split("\n")
        if len(out) < 2 or not out[1]:
            raise CLIError("The agentsecrets CLI was not found on %s." % host)
        REMOTE_INFO[host] = {"home": out[0], "cli": out[1]}
    return REMOTE_INFO[host]


def home_dir():
    host = current_host()
    return remote_info(host)["home"] if host else os.path.expanduser("~")


def cli_path():
    host = current_host()
    return remote_info(host)["cli"] if host else CLI


def clean(text):
    """Strip ANSI codes and spinner frames from terminal output."""
    text = ANSI.sub("", text)
    lines = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.split("\r")[-1].rstrip()  # keep only the last redraw of a line
        if SPINNER.match(line) and line.strip():
            continue
        lines.append(line)
    # A server outage puts a whole HTML error page in the CLI's message: keep only its title.
    out = re.sub(r"<!doctype html.*?(?:<title>(.*?)</title>.*?)?(?:</html>|\Z)", lambda m: m.group(1) or "",
                 "\n".join(lines), flags=re.S | re.I)
    return re.sub(r"\n{3,}", "\n\n", out).strip("\n")


def run_cli(args, cwd=None, env_name=None, answers=(), timeout=90, server=None):
    """Run `agentsecrets <args>` in a pty.

    `answers` is a list of (regex, text) pairs: when regex appears in the output
    (after the previous match), `text` is typed into the terminal, in order.
    `server` replaces the AgentSecrets server for this command (this Mac only).
    Returns (exit_code, cleaned_output).
    """
    host = current_host()
    if not host and not CLI:
        raise CLIError("The agentsecrets CLI was not found. Install it with: brew install the-17/tap/agentsecrets")
    # A "screen" TERM stops the CLI's TUI library from querying the terminal
    # (cursor position, background colour). Unanswered, each query costs a ~5 s
    # timeout; answered, the reply can be typed into a prompt as text.
    env = dict(os.environ, TERM="screen-256color", COLUMNS="200", LINES="50")
    env.pop("AGENTSECRETS_PROJECT_DIR", None)
    if env_name:
        env["AGENTSECRETS_ENV"] = env_name
    else:
        env.pop("AGENTSECRETS_ENV", None)
    if server:
        env["AGENTSECRETS_SERVER_URL"] = server
    if host:
        cmd = ["env", "-u", "AGENTSECRETS_PROJECT_DIR", "-u", "AGENTSECRETS_ENV",
               "TERM=screen-256color", "COLUMNS=200", "LINES=50"]
        if env_name:
            cmd.append("AGENTSECRETS_ENV=" + env_name)
        cmd = shlex.join(cmd + [remote_info(host)["cli"]] + list(args))
        if cwd:
            cmd = "cd %s && exec %s" % (shlex.quote(cwd), cmd)
        # -q keeps ssh's own "connection closed" line out of the CLI's output.
        ensure_master(host)
        argv = ssh_base() + ["-q", "-tt", host, cmd]
    else:
        argv = [CLI] + list(args)

    lock = contextlib.nullcontext() if is_read_only(args) else CLI_LOCK
    with lock:
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                # Set here, not in the parent: ssh reads the size once, as it starts.
                fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))
                if cwd and not host:
                    os.chdir(cwd)
                os.execve(argv[0], argv, env)
            finally:
                os._exit(127)

        buf, pos, pending = "", 0, list(answers)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")  # a read can end inside a character
        deadline = time.time() + timeout
        while True:
            if time.time() > deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                os.close(fd)
                raise CLIError("The agentsecrets command timed out.\n\n" + clean(buf))
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                try:
                    chunk = os.read(fd, 65536)
                except OSError as e:
                    if e.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                # Don't answer the TUI's terminal queries (cursor position, background
                # colour): a reply can land in a text prompt as typed input.
                buf += decoder.decode(chunk)
            if pending:
                m = re.search(pending[0][0], ANSI.sub("", buf[pos:]))
                if m:
                    text = pending.pop(0)[1]
                    # Send the text, then the Enter/Tab on its own so the TUI
                    # doesn't read it as part of a paste.
                    body, end = (text[:-1], text[-1]) if text[-1:] in "\r\t" else (text, "")
                    time.sleep(0.05)
                    if body:
                        os.write(fd, body.encode())
                    if end:
                        time.sleep(0.03)
                        os.write(fd, end.encode())
                    pos = len(buf)
        _, status = os.waitpid(pid, 0)
        os.close(fd)
    code = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else (status >> 8)
    if host and code == 255:
        raise CLIError("Lost the ssh connection to %s.\n\n%s" % (host, clean(buf)))
    return code, clean(buf)


def check(code, out, ok_markers=()):
    """Raise if the CLI reported a failure."""
    lowered = out.lower()
    failed = code != 0 or re.search(r"^\s*x |\[err-|failed to|incorrect password|not logged in", out, re.M | re.I)
    if ok_markers and any(m.lower() in lowered for m in ok_markers):
        failed = False
    if failed:
        raise CLIError(out or "The command failed.")
    return out


def table_rows(out):
    rows = []
    for line in out.split("\n"):
        if line.strip().startswith("│"):
            cells = [c.strip() for c in line.strip().strip("│").split("│")]
            rows.append(cells)
    return rows[1:] if rows else []  # drop header row


# ---------- project working directories ----------

CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def no_control_chars(text, what):
    """Text typed into a CLI prompt must not carry Enter/Tab etc. that would answer other prompts."""
    if CONTROL_CHARS.search(text or ""):
        raise CLIError("%s can't contain control characters." % what)
    return text


def valid_name(name, what="Name"):
    """A workspace or project name passed to the CLI as an argument, never as a flag."""
    if not isinstance(name, str) or not name.strip():
        raise CLIError("%s is required." % what)
    name = name.strip()
    if name.startswith("-") or CONTROL_CHARS.search(name):
        raise CLIError("Invalid %s %r: don't start with '-' or use control characters." % (what.lower(), name))
    return name


def valid_env(env):
    if env not in ENVS:
        raise CLIError("Unknown environment: %s" % env)
    return env


def safe_name(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name) or "_"


def project_path(name):
    host = current_host()
    root = "%s/%s" % (home_dir(), REMOTE_PROJECTS_DIR) if host else PROJECTS_DIR
    return os.path.join(root, safe_name(name))


def project_dir(name, relink=False):
    """A private folder bound to the project, so the CLI's cwd-based commands work."""
    name = valid_name(name, "Project")
    d = project_path(name)
    pj = os.path.join(d, ".agentsecrets", "project.json")
    linked = not relink and read_json(pj).get("project_name") == name
    if not linked:
        with preserve_selected_project():
            seed_project_dir(d)
            code, out = run_cli(["project", "use", name], cwd=d)
            check(code, out)
    return d


def seed_project_dir(d):
    """Give the folder its own project.json stub.

    The CLI finds its project by walking up from cwd; without a stub it would
    find ~/.agentsecrets/project.json and re-bind your home folder instead.
    """
    pj = os.path.join(d, ".agentsecrets", "project.json")
    if current_host():
        q, stub = shlex.quote(pj), shlex.quote(json.dumps({"environment": "development"}))
        remote_sh("umask 077; mkdir -p %s && { [ -e %s ] || printf %%s %s > %s; }"
                  % (shlex.quote(os.path.dirname(pj)), q, stub, q))
        return
    os.makedirs(os.path.join(d, ".agentsecrets"), mode=0o700, exist_ok=True)
    if not os.path.exists(pj):
        with open(pj, "w") as f:
            json.dump({"environment": "development"}, f)


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def read_json(path):
    """Read a JSON file on the current target."""
    if not current_host():
        return _read_json(path)
    try:
        data = json.loads(remote_sh("cat %s 2>/dev/null" % shlex.quote(path)))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class preserve_selected_project:
    """`project use/create` also changes the CLI's globally selected project.
    Put it back afterwards, so the GUI doesn't change what your terminal uses."""

    def __enter__(self):
        self.before = read_json(os.path.join(home_dir(), ".agentsecrets/config.json")).get("selected_project_id")

    def __exit__(self, *exc):
        after = read_json(os.path.join(home_dir(), ".agentsecrets/config.json")).get("selected_project_id")
        home = read_json(os.path.join(home_dir(), ".agentsecrets/project.json"))
        if self.before and after != self.before and home.get("project_id") == self.before:
            run_cli(["project", "use", home["project_name"]], cwd=home_dir())
        return False


def remove_project_dir(name):
    if current_host():
        remote_sh("rm -rf -- %s" % shlex.quote(project_path(name)))
    else:
        shutil.rmtree(project_path(name), ignore_errors=True)


def data_file(name):
    """Per-target local file. Remote hosts' caches stay on this Mac too."""
    host = current_host()
    if not host:
        return os.path.join(DATA_DIR, name)
    d = os.path.join(DATA_DIR, "hosts", safe_name(host))
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, name)


def with_password(answers, password):
    if password:
        no_control_chars(password, "Password")
        answers = list(answers) + [(PASSWORD_PROMPT, password + "\r")]
    return answers


# ---------- actions ----------

def get_status():
    code, out = run_cli(["status"])
    info = {}
    for line in out.split("\n"):
        m = re.match(r"\s*([A-Za-z ]+):\s{2,}(.*)$", line)
        if m:
            info[m.group(1).strip()] = m.group(2).strip()
    return {"raw": out, "info": info, "loggedIn": "Logged in as" in info}


def list_workspaces():
    code, out = run_cli(["workspace", "list"])
    check(code, out)
    result = []
    for line in out.split("\n"):
        m = re.match(r"^\s*(→)?\s+(.+?)\s+\((\w+)\)\s*$", line)
        if m:
            result.append({"name": m.group(2), "type": m.group(3), "active": bool(m.group(1))})
    return result


def list_projects():
    code, out = run_cli(["project", "list"])
    check(code, out)
    if "no projects" in out.lower():
        return []
    result = []
    for cells in table_rows(out):
        if len(cells) < 3:
            continue
        name = cells[0]
        active = name.startswith("→")
        result.append({"name": name.lstrip("→ ").strip(), "workspace": cells[1],
                       "description": cells[2], "active": active})
    return result


def list_secrets(project):
    # The CLI's cloud list hides failures: with the server down it reports "No secrets
    # found" and exits 0. So add the keys in the keychain, which needs no server or login.
    # shortcut: a key deleted on another machine stays listed, until the CLI reports cloud errors.
    d = project_dir(project)
    try:
        cloud = run_cli(["secrets", "list", "--remote"], cwd=d, timeout=20)
    except CLIError as e:
        cloud = 1, str(e)
    local = run_cli(["secrets", "list"], cwd=d)
    keys = {}
    for cells in table_rows(cloud[1]) + table_rows(local[1]):
        if len(cells) >= 4:
            s = keys.setdefault(cells[0], {"key": cells[0], **dict.fromkeys(ENVS, False)})
            for env, cell in zip(ENVS, cells[1:]):
                s[env] = s[env] or cell == "*"
    if not keys:
        for code, out in (cloud, local):
            check(code, out, ok_markers=["No secrets found"])
    return list(keys.values())


# ---------- workspace allowlist ----------
# The proxy only injects credentials into requests to these domains.

DOMAIN_RE = re.compile(r"^[A-Za-z0-9*]([A-Za-z0-9*.-]*[A-Za-z0-9])?(:[0-9]+)?$")


def list_allowlist():
    code, out = run_cli(["workspace", "allowlist", "list"])
    check(code, out, ok_markers=["No domains in allowlist"])
    return [{"domain": c[0], "addedBy": c[1], "addedAt": c[2]} for c in table_rows(out) if len(c) >= 3]


def allowlist_logs():
    code, out = run_cli(["workspace", "allowlist", "logs"])
    check(code, out, ok_markers=["No allowlist activity"])
    return [{"time": c[0], "domain": c[1], "user": c[2], "action": c[3]} for c in table_rows(out) if len(c) >= 4]


def valid_domain(d):
    d = d.strip().lower()
    for prefix in ("https://", "http://"):
        if d.startswith(prefix):
            d = d[len(prefix):]
    d = d.split("/")[0]
    if not DOMAIN_RE.match(d):
        raise CLIError("Not a valid domain: %r" % d)
    return d


# ---------- unset keys ----------
# AgentSecrets only stores keys that have a value, and never hands values back
# (they're redacted even from child processes). So a key copied to another
# project starts as a local placeholder: shown as "Unset" in every environment
# until you give it a value somewhere.

# Requests run in parallel; without this lock a refresh could write back a list
# read just before a key was added, and drop that key.
PENDING_LOCK = threading.RLock()


def load_pending():
    return _read_json(data_file("unset_keys.json"))


def save_pending(data):
    data = {p: sorted(set(keys)) for p, keys in data.items() if keys}
    fd = os.open(data_file("unset_keys.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)


def add_pending(project, keys):
    with PENDING_LOCK:
        data = load_pending()
        data[project] = data.get(project, []) + list(keys)
        save_pending(data)


def remove_pending(project, keys):
    with PENDING_LOCK:
        data = load_pending()
        data[project] = [k for k in data.get(project, []) if k not in keys]
        save_pending(data)


def rename_pending(old, new):
    with PENDING_LOCK:
        data = load_pending()
        if old in data:
            data[new] = data.get(new, []) + data.pop(old)
            save_pending(data)


def secrets_with_pending(project):
    keys = list_secrets(project)
    known = {s["key"] for s in keys}
    with PENDING_LOCK:
        saved = load_pending().get(project, [])
        pending = [k for k in saved if k not in known]
        if len(pending) != len(saved):
            remove_pending(project, known)  # placeholders that now have a value somewhere
    for k in pending:
        keys.append({"key": k, "development": False, "staging": False, "production": False, "placeholder": True})
    return sorted(keys, key=lambda s: s["key"])


# The CLI has no command to move or copy a single secret (nothing takes a target
# project, and `environment copy` only copies a whole environment). So this chains
# documented commands: `secrets pull` syncs the source into the keychain,
# `agentsecrets env -- <cmd>` injects it into a child process, and that child runs
# `agentsecrets secrets set` for the target. Values are never printed or shown.
SET_FROM_ENV = """
import os, subprocess, sys
cli, target, target_env, keys = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
missing = [k for k in keys if k not in os.environ]
if missing:
    print("Missing in source: " + ", ".join(missing)); sys.exit(3)
env = dict(os.environ, AGENTSECRETS_ENV=target_env)
sys.exit(subprocess.call([cli, "secrets", "set"] + ["%s=%s" % (k, os.environ[k]) for k in keys], cwd=target, env=env))
"""


# ---------- local first ----------
# `secrets set` writes the keychain, then the cloud. To save without waiting for the
# cloud, it runs against this app's own /local-store endpoint, which accepts the
# encrypted upload and drops it. The key is then queued (names only, never values)
# and pushed from the keychain in the background until the cloud has it.
# shortcut: last write wins, a push overwrites a newer value set on another machine.

LOCAL_STORE = "http://127.0.0.1:%d/local-store/api" % PORT
# Also answers the CLI's session refresh, which it insists on before touching the
# keychain. Only used while the cloud is down, so it can't race with a real refresh.
LOCAL_STORE_OFFLINE = "http://127.0.0.1:%d/local-store-offline/api" % PORT
QUEUE_LOCK = threading.RLock()  # the queue file
PUSH_LOCK = threading.Lock()    # one push run at a time
PUSH_WAKE = threading.Event()
PUSH = {"error": "", "password": ""}  # the password is only kept in memory, for production keys


def load_unpushed():
    """{project: {"KEY|env": id}}; the id changes with every save."""
    with QUEUE_LOCK:
        return _read_json(data_file("unpushed.json"))


def edit_unpushed(change):
    with QUEUE_LOCK:
        data = load_unpushed()
        change(data)
        path = data_file("unpushed.json")
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({p: cells for p, cells in data.items() if cells}, f, indent=1)
        os.replace(path + ".tmp", path)


def cloud_up():
    try:
        return run_cli(["server", "status"], timeout=15)[0] == 0
    except CLIError:
        return False


def save_secrets(project, pairs, env, password):
    """Set keys in one environment or "all"."""
    d = project_dir(project)
    kv = ["%s=%s" % (k, v) for k, v in pairs.items()]
    if env == "all":
        args, env_name = ["secrets", "set", "--all-envs"] + kv, None
        answers = with_password([(r"Continue\? \(y/n\)", "y\r")], password)
    else:
        args, env_name = ["secrets", "set"] + kv, env
        answers = with_password([], password)

    def save(server=None):
        return run_cli(args, cwd=d, env_name=env_name, answers=answers, server=server)

    if current_host():  # /local-store isn't reachable from there
        return check(*save())
    code, out = save(LOCAL_STORE)
    if code != 0 and "session" in out.lower():  # the CLI's login token needs a refresh
        if cloud_up():
            return check(*save())
        code, out = save(LOCAL_STORE_OFFLINE)
    check(code, out)
    if "could not store secrets in OS keychain" in out:  # e.g. too large for it: the cloud is the only place
        return check(*save())
    if password:
        PUSH["password"] = password
    cells = {"%s|%s" % (k, e): time.time_ns() for k in pairs for e in (ENVS if env == "all" else [env])}
    edit_unpushed(lambda data: data.setdefault(project, {}).update(cells))
    PUSH_WAKE.set()
    return out


def push_unpushed():
    """Push every queued key from the keychain to the cloud."""
    with PUSH_LOCK:
        queue = load_unpushed()
        if not queue:
            PUSH["error"] = ""
            return
        # Checked first, because a push holds CLI_LOCK and would make saves wait for a dead server.
        if not cloud_up():
            PUSH["error"] = "The AgentSecrets cloud can't be reached. Your keys are saved on this Mac and will be pushed when it's back."
            return
        errors = []
        for project, cells in queue.items():
            for cell, saved in cells.items():
                key, env = cell.split("|")
                if env == "production" and not PUSH["password"]:
                    errors.append("%s (production) is saved on this Mac. Set any production value to enter your password and push it." % key)
                    continue
                try:
                    d = project_dir(project)
                    code, out = run_cli(["env", "--", "/usr/bin/python3", "-I", "-c", SET_FROM_ENV, cli_path(), d, env, key],
                                        cwd=d, env_name=env, timeout=60,
                                        answers=with_password([], PUSH["password"] if env == "production" else ""))
                    if code != 3:  # 3: no longer in the keychain, so there is nothing to push
                        check(code, out)
                except CLIError as e:
                    errors.append("%s (%s): %s" % (key, env, e))
                    continue

                def done(data):  # unless it was saved again meanwhile
                    if data.get(project, {}).get(cell) == saved:
                        del data[project][cell]
                edit_unpushed(done)
        PUSH["error"] = "\n".join(errors)


def push_loop():
    while True:
        try:
            push_unpushed()
        except Exception as e:  # noqa: BLE001
            PUSH["error"] = "%s: %s" % (type(e).__name__, e)
        PUSH_WAKE.wait(60)
        PUSH_WAKE.clear()


def delete_secret(project_dir_, key, env, password):
    answers = [(r"\(y/n\)", "y\r")] if env == "production" else []
    check(*run_cli(["secrets", "delete", key], cwd=project_dir_, env_name=env,
                   answers=with_password(answers, password if env == "production" else "")))


def transfer(src, dst, keys, password, move=True, src_env=None, dst_env=None, present=None):
    """Move (default) or copy keys with their values.

    Between projects: each environment goes to the same environment; ones where
    the key isn't set stay unset. With src_env/dst_env: one environment to another
    (same or different project). `present` ({key: {env: bool}}) is what the UI
    already knows; it saves listing the source again."""
    pairs = [(src_env, dst_env or src_env)] if src_env else [(e, e) for e in ENVS]
    if src == dst and all(a == b for a, b in pairs):
        raise CLIError("Drop it somewhere else.")
    if present is None:
        present = {s["key"]: s for s in list_secrets(src)}
    keys = [k for k in keys if k in present]
    src_dir, dst_dir = project_dir(src), project_dir(dst)
    done = []
    for from_env, to_env in pairs:
        env_keys = [k for k in keys if present[k].get(from_env)]
        if not env_keys:
            continue
        args = ["env", "--", "/usr/bin/python3", "-I", "-c", SET_FROM_ENV, cli_path(), dst_dir, to_env] + env_keys
        answers = with_password([], password if "production" in (from_env, to_env) else "")
        code, out = run_cli(args, cwd=src_dir, env_name=from_env, answers=answers)
        if code == 3:  # not in the keychain yet: sync it from the cloud once, then retry
            push_unpushed()  # the pull would overwrite values the cloud doesn't have yet
            if load_unpushed().get(src):
                raise CLIError("%s has keys that aren't in the cloud yet. Try again once they are." % src)
            check(*run_cli(["secrets", "pull", "--force"], cwd=src_dir, env_name=from_env))
            code, out = run_cli(args, cwd=src_dir, env_name=from_env, answers=answers)
        check(code, out)
        done.append((from_env, env_keys))
    if src != dst:
        remove_pending(dst, keys)
    if move:
        for from_env, env_keys in done:
            for k in env_keys:
                delete_secret(src_dir, k, from_env, password)
        if src != dst:
            remove_pending(src, keys)
    return {"envs": [e for e, _ in done]}


def valid_key(key):
    if not isinstance(key, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", key):
        raise CLIError("Invalid key %r: use letters, digits, _ . - and don't start with a digit." % key)
    return key


def handle(action, p):
    env = p.get("env")
    if env is not None and env not in ENVS and env != "all":
        raise CLIError("Unknown environment: %s" % env)
    pw = p.get("password") or ""

    if action == "host.add":
        host = p["ssh"].strip()
        if not SSH_DEST_RE.match(host):
            raise CLIError("Enter an ssh destination like user@host or a Host from ~/.ssh/config.")
        remote_info(host)  # connects, so a typo fails here and not after saving
        data = load_hosts()
        if host not in data["hosts"]:
            data["hosts"].append(host)
        data["active"] = host
        save_hosts(data)
        return data
    if action == "host.select":
        data = load_hosts()
        host = p.get("ssh") or None
        if host and host not in data["hosts"]:
            raise CLIError("Unknown host: %s" % host)
        data["active"] = host
        save_hosts(data)
        return data
    if action == "host.remove":
        data = load_hosts()
        host = p["ssh"]
        data["hosts"] = [h for h in data["hosts"] if h != host]
        if data["active"] == host:
            data["active"] = None
        save_hosts(data)
        REMOTE_INFO.pop(host, None)
        shutil.rmtree(os.path.join(DATA_DIR, "hosts", safe_name(host)), ignore_errors=True)
        return data

    if action == "workspace.switch":
        return check(*run_cli(["workspace", "switch", valid_name(p["name"], "Workspace")]))
    if action == "workspace.create":
        return check(*run_cli(["workspace", "create", valid_name(p["name"], "Workspace")]))

    if action == "allowlist.add":
        domains = [valid_domain(d) for d in p["domains"] if d.strip()]
        if not domains:
            raise CLIError("Enter at least one domain.")
        return check(*run_cli(["workspace", "allowlist", "add"] + domains,
                              answers=with_password([], pw)))
    if action == "allowlist.remove":
        return check(*run_cli(["workspace", "allowlist", "remove", valid_domain(p["domain"])],
                              answers=with_password([], pw)))

    if action == "project.create":
        name = valid_name(p["name"], "Project")
        description = no_control_chars(p.get("description") or "", "Description")
        d = project_path(name)
        with preserve_selected_project():
            seed_project_dir(d)
            code, out = run_cli(["project", "create", name], cwd=d,
                                answers=[("Description", description + "\r")])
        out = check(code, out)
        if "created" not in out.lower():
            raise CLIError(out or "Project was not created.")
        return out
    if action == "project.update":
        name = valid_name(p["name"], "Project")
        new_name = valid_name(p["newName"], "Project") if (p.get("newName") or "").strip() else ""
        description = no_control_chars(p.get("description") or "", "Description")
        code, out = run_cli(["project", "update", name], answers=[
            ("New Project Name", new_name + "\t"),
            ("New Description", description + "\r"),
        ])
        out = check(code, out)
        if new_name and new_name != name:
            remove_project_dir(name)
            rename_pending(name, new_name)
            edit_unpushed(lambda data: name in data and data.setdefault(new_name, {}).update(data.pop(name)))
        return out
    if action == "project.delete":
        name = valid_name(p["name"], "Project")
        code, out = run_cli(["project", "delete", name],
                            answers=with_password([("cannot be undone", "y")], pw))
        out = check(code, out)
        if "deleted" not in out.lower():
            raise CLIError(out or "Project was not deleted.")
        remove_project_dir(name)
        remove_pending(name, load_pending().get(name, []))
        edit_unpushed(lambda data: data.pop(name, None))
        return out

    if action == "secret.set":
        pairs = p.get("pairs") or {p["key"].strip(): p.get("value", "")}
        for key in pairs:
            valid_key(key)
        out = save_secrets(valid_name(p["project"], "Project"), pairs, env, pw)
        remove_pending(p["project"], list(pairs))
        return out
    if action == "secret.delete":
        key = valid_key(p["key"])
        if "%s|%s" % (key, env) in load_unpushed().get(p["project"], {}):
            push_unpushed()  # the CLI can't delete a key the cloud doesn't know
        return delete_secret(project_dir(p["project"]), key, env, pw)
    if action == "secret.copykeys":
        src, dst = valid_name(p["from"], "Project"), valid_name(p["to"], "Project")
        if src == dst:
            raise CLIError("Drop it on a different project.")
        add_pending(dst, [valid_key(k) for k in p["keys"]])
        return "ok"
    if action == "secret.transfer":
        return transfer(valid_name(p["from"], "Project"), valid_name(p["to"], "Project"),
                        [valid_key(k) for k in p["keys"]], pw, move=bool(p.get("move")),
                        src_env=p.get("fromEnv") and valid_env(p["fromEnv"]),
                        dst_env=p.get("toEnv") and valid_env(p["toEnv"]), present=p.get("present"))
    if action == "secret.addkey":
        add_pending(valid_name(p["project"], "Project"), [valid_key(p["key"].strip())])
        return "ok"
    if action == "secret.unsetkey":
        remove_pending(valid_name(p["project"], "Project"), [valid_key(p["key"])])
        return "ok"

    if action == "env.copy":
        src, dst = valid_env(p["from"]), valid_env(p["to"])
        d = project_dir(p["project"])
        return check(*run_cli(["environment", "copy", src, dst], cwd=d,
                              answers=[(r"Continue\? \(y/n\)", "y\r")]), ok_markers=["Nothing to copy"])
    if action == "env.clean":
        d = project_dir(p["project"])
        return check(*run_cli(["environment", "clean"], cwd=d, env_name=env,
                              answers=with_password([(r"Continue\? \(y/n\)", "y\r")], pw)),
                     ok_markers=["No secrets found"])

    raise CLIError("Unknown action: %s" % action)


# ---------- snapshot ----------
# The last results of every list call (names only, never values), so the UI can
# show something instantly at launch and on every switch, then refresh.

SNAPSHOT_LOCK = threading.Lock()


def remember(kind, value, project=None):
    with SNAPSHOT_LOCK:
        snap = _read_json(data_file("snapshot.json"))
        if project is None:
            snap[kind] = value
        else:
            snap.setdefault(kind, {})[project] = value
        fd = os.open(data_file("snapshot.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(snap, f)
    return value


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        # Block DNS rebinding and other sites calling this server.
        return self.headers.get("Host", "") in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)

    def _token_ok(self):
        # Other local users and processes can reach 127.0.0.1 too, so every API call needs the
        # per-run token. It is only handed out in the 0600 url file and the URL fragment the
        # app opens, never by the server.
        return hmac.compare_digest(self.headers.get("X-Token", "").encode(), TOKEN.encode())

    def _allowed(self):
        if not self._host_ok():
            return False
        return urlparse(self.path).path == "/" or self._token_ok()

    def _set_target(self):
        """Point this request at the host the UI is showing."""
        host = self.headers.get("X-Host") or None
        if host and host not in load_hosts()["hosts"]:
            raise CLIError("Unknown host: %s" % host)
        TARGET.host = host

    def _local_store(self, path):
        """Stand-in for the AgentSecrets server, see LOCAL_STORE. Keeps nothing."""
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if path.endswith("/api/secrets/"):
            return self._send(200, {"data": {}})
        if path == "/local-store-offline/api/auth/refresh/":
            # Already expired, so the CLI gets a real session as soon as the cloud is back.
            return self._send(200, {"access_token": "offline", "expires_at": "2000-01-01T00:00:00Z"})
        return self._send(503, {"message": "not available in the local store"})

    def do_GET(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            self._set_target()
            if url.path == "/":
                with open(UI_FILE, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if url.path == "/api/hosts":
                return self._send(200, load_hosts())
            if url.path == "/api/unpushed":
                return self._send(200, {"queue": load_unpushed(), "error": "" if current_host() else PUSH["error"]})
            if url.path == "/api/snapshot":
                with SNAPSHOT_LOCK:
                    return self._send(200, _read_json(data_file("snapshot.json")))
            if url.path == "/api/status":
                return self._send(200, remember("status", get_status()))
            if url.path == "/api/workspaces":
                return self._send(200, remember("workspaces", list_workspaces()))
            if url.path == "/api/allowlist":
                return self._send(200, {"domains": list_allowlist(), "logs": allowlist_logs()})
            if url.path == "/api/projects":
                return self._send(200, remember("projects", list_projects()))
            if url.path == "/api/secrets":
                return self._send(200, remember("secrets", secrets_with_pending(q["project"]), q["project"]))
            return self._send(404, {"error": "not found"})
        except CLIError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def do_POST(self):
        if self._host_ok() and self.path.startswith("/local-store"):
            return self._local_store(urlparse(self.path).path)
        if not self._host_ok() or not self._token_ok():
            return self._send(403, {"error": "forbidden"})
        url = urlparse(self.path)
        try:
            self._set_target()
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            if url.path == "/api/quit":
                self._send(200, {"ok": True})
                threading.Thread(target=self.server.shutdown).start()
                return
            if url.path.startswith("/api/do/"):
                result = handle(url.path[len("/api/do/"):], payload)
                return self._send(200, {"ok": True, "result": result})
            return self._send(404, {"error": "not found"})
        except KeyError as e:
            return self._send(400, {"error": "Missing field: %s" % e})
        except CLIError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})


def prelink_projects():
    """Link every project's folder once, so the first switch to it is instant."""
    try:
        for p in list_projects():
            project_dir(p["name"])
    except Exception as e:  # noqa: BLE001
        print("prelink:", e)


def main():
    os.makedirs(PROJECTS_DIR, mode=0o700, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    threading.Thread(target=prelink_projects, daemon=True).start()
    url_file = os.path.join(DATA_DIR, "url")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        # Already running (e.g. the app was opened twice): just show it again.
        if os.path.exists(url_file) and "--no-browser" not in sys.argv:
            with open(url_file) as f:
                webbrowser.open(f.read().strip())
            sys.exit(0)
        print("Port %d is busy. Set AGENTSECRETS_GUI_PORT to use another port." % PORT)
        sys.exit(1)
    base = "http://127.0.0.1:%d/" % PORT
    # The token rides in the fragment, which browsers never send to the server.
    url = base + "#t=" + TOKEN
    fd = os.open(url_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    os.write(fd, url.encode())
    os.close(fd)
    print("AgentSecrets Manager running at", url if sys.stdout.isatty() else base)
    print("Press Ctrl+C to stop.")
    threading.Thread(target=push_loop, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
