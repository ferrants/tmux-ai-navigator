"""End-to-end against a private tmux server (-L), never the user's own server.

Starts a fake "agent" process inside a pane, writes a matching Claude session file, and
checks discovery, the picker window toggle, and switching an attached client to the agent.
"""
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from tmux_ai_navigator import proc, stash  # noqa: E402
from tmux_ai_navigator.cli import main  # noqa: E402
from tmux_ai_navigator.tmux import Tmux  # noqa: E402

SOCK = f"ainav-test-{os.getpid()}"


def kill_server(sock, env=None):
    """Stop a test server and remove its socket file, which tmux leaves behind."""
    subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, env=env)
    tmpdir = (env or os.environ).get("TMUX_TMPDIR") or "/tmp"
    try:
        os.remove(os.path.join(tmpdir, f"tmux-{os.getuid()}", sock))
    except OSError:
        pass


def pty_command(cmd):
    """Run cmd under a pseudo-terminal (util-linux and BSD `script` differ)."""
    if sys.platform == "darwin":
        return ["script", "-q", "/dev/null", "sh", "-c", cmd]
    return ["script", "-qfc", cmd, "/dev/null"]


def wait_for(fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    return None


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class TmuxIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = Tmux(socket_name=SOCK)
        # keep seen/later state away from the user's real state dir (also for picker windows,
        # which inherit the test server's environment)
        cls.state_home = tempfile.mkdtemp()
        os.environ["XDG_STATE_HOME"] = cls.state_home
        os.environ["XDG_CACHE_HOME"] = tempfile.mkdtemp()
        env = dict(os.environ)
        env.pop("TMUX", None)
        cls.env = env
        subprocess.run(["tmux", "-L", SOCK, "-f", "/dev/null", "new-session", "-d", "-s", "home",
                        "-x", "120", "-y", "40"], check=True, env=env)
        subprocess.run(["tmux", "-L", SOCK, "new-session", "-d", "-s", "work", "-n", "agentwin"],
                       check=True, env=env)
        # no notifications from the watcher the plugin starts
        subprocess.run(["tmux", "-L", SOCK, "set", "-g", "@ainav-notify", "off"], check=True, env=env)
        # the "agent": a child of the pane's shell, like claude under bash
        cls.t.run("send-keys", "-t", "work:agentwin", "exec sleep 600 & wait", "Enter")
        cls.pane = cls.t.run("display", "-p", "-t", "work:agentwin", "#{pane_id}").strip()
        shell = int(cls.t.run("display", "-p", "-t", cls.pane, "#{pane_pid}").strip())

        def child():
            out = subprocess.run(["pgrep", "-P", str(shell), "sleep"], capture_output=True, text=True).stdout
            return int(out.split()[0]) if out.split() else None
        cls.agent_pid = wait_for(child)
        assert cls.agent_pid, "fake agent did not start"
        cls.sessions = tempfile.mkdtemp()
        start = proc.snapshot().info(cls.agent_pid)[1]
        with open(os.path.join(cls.sessions, f"{cls.agent_pid}.json"), "w") as f:
            json.dump({"pid": cls.agent_pid, "sessionId": "test-session", "cwd": "/tmp", "name": "fake-agent",
                       "status": "idle", "statusUpdatedAt": int(time.time() * 1000) - 120000,
                       "startedAt": int(time.time() * 1000) - 7200000,
                       "procStart": start, "pidDomain": proc.pid_domain(), "kind": "interactive"}, f)
        # stale file: dead pid
        with open(os.path.join(cls.sessions, "999999.json"), "w") as f:
            json.dump({"pid": 999999, "sessionId": "dead", "kind": "interactive"}, f)

    @classmethod
    def tearDownClass(cls):
        kill_server(SOCK)

    def run_cli(self, *args):
        from io import StringIO
        from contextlib import redirect_stdout
        buf = StringIO()
        with redirect_stdout(buf):
            rc = main(["-L", SOCK, "--sessions-dir", self.sessions, *args])
        return rc, buf.getvalue()

    def test_list_finds_agent_in_its_pane(self):
        rc, out = self.run_cli("list", "--json")
        self.assertEqual(rc, 0)
        agents = json.loads(out)
        self.assertEqual(len(agents), 1)
        a = agents[0]
        self.assertEqual((a["name"], a["pane_id"], a["tmux_session"], a["window_name"]),
                         ("fake-agent", self.pane, "work", "agentwin"))
        index = self.t.run("display", "-p", "-t", self.pane, "#{window_index}").strip()
        self.assertEqual(a["location"], f"work:{index}")

    def test_pin_toggles_and_lists(self):
        rc, _ = self.run_cli("pin", "--pane", self.pane)
        self.assertEqual(rc, 0)
        _, out = self.run_cli("list", "--json")
        self.assertTrue(json.loads(out)[0]["pinned"])
        self.run_cli("pin", "--pane", self.pane)
        _, out = self.run_cli("list", "--json")
        self.assertFalse(json.loads(out)[0]["pinned"])

    def test_open_toggles_picker_window(self):
        home_pane = self.t.run("display", "-p", "-t", "home:", "#{pane_id}").strip()
        self.assertEqual(self.run_cli("open", "--pane", home_pane)[0], 0)
        wins = self.t.run("list-windows", "-t", "home", "-F", "#{window_id} #{window_name} #{@ainav_window}")
        picker = [l.split()[0] for l in wins.splitlines() if l.endswith(" 1")]
        self.assertEqual(len(picker), 1, wins)
        # opening again from another pane replaces rather than duplicates
        self.run_cli("open", "--pane", home_pane)
        wins = self.t.run("list-windows", "-t", "home", "-F", "#{window_id} #{@ainav_window}")
        self.assertEqual(sum(1 for l in wins.splitlines() if l.endswith(" 1")), 1)
        picker = [l.split()[0] for l in wins.splitlines() if l.endswith(" 1")][0]
        # pressing the key inside the picker closes it
        ppane = self.t.run("display", "-p", "-t", picker, "#{pane_id}").strip()
        self.run_cli("open", "--pane", ppane)
        wins = self.t.run("list-windows", "-t", "home", "-F", "#{@ainav_window}")
        self.assertNotIn("1", wins.split())

    def state(self):
        from tmux_ai_navigator.state import State
        return State(os.path.join(self.state_home, "tmux-ai-navigator"))

    def agent(self):
        return json.loads(self.run_cli("list", "--json")[1])[0]

    def test_done_until_seen(self):
        with self.state().update() as d:   # first use an hour ago: the agent finished after that
            d["servers"] = {self.t.server_pid(): {"seen": {}, "visible": [], "created": time.time() - 3600}}
        self.assertTrue(self.agent()["done"])
        client = self.attach("work")
        try:
            wait_for(lambda: self.t.clients())
            self.t.run("select-window", "-t", "work:agentwin")
            self.assertEqual(self.run_cli("seen")[0], 0)
            self.assertFalse(self.agent()["done"])          # on screen now
            self.t.run("new-window", "-t", "work:")
            self.run_cli("seen")                             # left it: seen when it left the screen
            self.assertFalse(self.agent()["done"])
        finally:
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()

    def test_plugin_hooks_record_seen(self):
        sock = self.t.run("display", "-p", "#{socket_path}").strip()
        env = dict(self.env, TMUX=f"{sock},0,0")
        subprocess.run(["bash", os.path.join(HERE, "..", "tmux-ai-navigator.tmux")], env=env, check=True)
        hooks = self.t.run("show-hooks", "-g")
        self.assertIn("after-select-window[87]", hooks)
        self.assertIn("client-detached[87]", hooks)
        subprocess.run(["bash", os.path.join(HERE, "..", "tmux-ai-navigator.tmux")], env=env, check=True)
        self.assertEqual(self.t.run("show-hooks", "-g").count("after-select-window["), 1)  # no duplicates
        def seen():
            return self.state().read()["servers"].get(self.t.server_pid(), {}).get("seen", {}).get(self.pane, 0)
        before = seen()
        client = self.attach("work")
        try:
            wait_for(lambda: self.t.clients())
            self.t.run("new-window", "-t", "work:")
            self.t.run("select-window", "-t", "work:agentwin")
            got = wait_for(lambda: seen() > before, timeout=8)
            self.assertTrue(got, "hook did not record the pane as seen")
        finally:
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()

    def run_plugin(self):
        sock = self.t.run("display", "-p", "#{socket_path}").strip()
        env = dict(self.env, TMUX=f"{sock},0,0")
        subprocess.run(["bash", os.path.join(HERE, "..", "tmux-ai-navigator.tmux")], env=env, check=True)

    def prefix_binding(self, key):
        for line in self.t.run("list-keys", "-T", "prefix").splitlines():
            parts = line.split()
            if "prefix" in parts[:-1] and parts[parts.index("prefix") + 1] == key:
                return line
        return ""

    def test_plugin_leaves_existing_bindings_alone(self):
        try:
            self.t.run("bind-key", "a", "send-prefix")
            self.t.run("bind-key", "-r", "u", "resize-pane", "-U")  # list-keys shows "-r" before the key
            self.run_plugin()
            self.assertIn("send-prefix", self.prefix_binding("a"))
            self.assertIn("resize-pane", self.prefix_binding("u"))
            self.t.run("unbind-key", "u")
            self.run_plugin()  # now free: taken
            self.assertIn("tmux-ai-nav", self.prefix_binding("u"))
            self.run_plugin()  # our own binding from a previous load is fine to replace
            self.assertIn("tmux-ai-nav", self.prefix_binding("u"))
            self.t.run("set", "-g", "@ainav-key", "a")  # chosen explicitly: take it
            self.run_plugin()
            self.assertIn("tmux-ai-nav", self.prefix_binding("a"))
        finally:
            self.t.run("set", "-gu", "@ainav-key", check=False)
            self.t.run("unbind-key", "a", check=False)
            self.t.run("unbind-key", "u", check=False)

    def test_popup_opens_and_jumps(self):
        version = self.t.run("display", "-p", "#{version}").strip()
        major_minor = re.match(r"(\d+)\.(\d+)", version)
        if major_minor and tuple(map(int, major_minor.groups())) < (3, 2):
            self.skipTest(f"tmux {version} has no display-popup")
        # the popup gets the server's environment: point it at the test's session files
        config = tempfile.mkdtemp()
        os.symlink(self.sessions, os.path.join(config, "sessions"))
        self.t.run("set-environment", "-g", "CLAUDE_CONFIG_DIR", config)
        client = self.attach("home")
        try:
            self.run_plugin()
            self.assertIn("--popup", self.prefix_binding("a"))
            tty = wait_for(lambda: (self.t.clients() or [None])[0])
            self.assertTrue(tty, "client did not attach")

            def ui_running():
                out = subprocess.run(["pgrep", "-f", f"tmux_ai_navigator.cli.*{SOCK} ui --here"], capture_output=True, text=True).stdout
                return out.split()
            client.stdin.write(b"\x02a")  # prefix (C-b) then a
            client.stdin.flush()
            self.assertTrue(wait_for(ui_running), "picker did not open in a popup")
            time.sleep(0.8)
            client.stdin.write(b"\r")
            client.stdin.flush()
            got = wait_for(lambda: self.t.client_format(tty, "#{session_name} #{pane_id}").strip()
                           == f"work {self.pane}")
            self.assertTrue(got, self.t.client_format(tty, "#{session_name} #{pane_id}"))
            self.assertTrue(wait_for(lambda: not ui_running()), "popup did not close after the jump")
        finally:
            self.t.run("set-environment", "-gu", "CLAUDE_CONFIG_DIR", check=False)
            self.t.run("unbind-key", "a", check=False)
            self.t.run("unbind-key", "u", check=False)
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()

    def test_jump_saves_back_view_and_reopens_on_it(self):
        client = self.attach("home")
        try:
            tty = wait_for(lambda: (self.t.clients() or [None])[0])
            self.assertTrue(tty, "client did not attach")
            home_pane = self.t.run("display", "-p", "-t", "home:", "#{pane_id}").strip()

            def picker_pane():
                for line in self.t.run("list-panes", "-a", "-F", "#{pane_id} #{@ainav_window}").splitlines():
                    if line.endswith(" 1"):
                        return line.split()[0]
            def screen(pane):
                return self.t.run("capture-pane", "-p", "-t", pane, check=False)

            self.run_cli("open", "--client", tty, "--pane", home_pane)
            pp = wait_for(picker_pane)
            self.assertTrue(wait_for(lambda: "fake-agent" in screen(pp) or "agentwin" in screen(pp)), screen(pp))
            self.assertIn(" home ", screen(pp).splitlines()[0])  # the opener's session tab
            self.t.run("send-keys", "-t", pp, "-l", "agentwin")
            time.sleep(0.4)
            self.t.run("send-keys", "-t", pp, "Enter")
            self.assertTrue(wait_for(lambda: self.t.client_format(tty, "#{pane_id}").strip() == self.pane))
            back = wait_for(lambda: self.state().read()["servers"].get(str(self.t.server_pid()), {}).get("back"))
            self.assertTrue(back, self.state().read())
            self.assertEqual((back["scope"]["kind"], back["query"]), ("all", "agentwin"))
            # reopen: the picker starts on the back tab with the search restored
            self.t.run("switch-client", "-c", tty, "-t", "home")
            self.run_cli("open", "--client", tty, "--pane", home_pane)
            pp = wait_for(picker_pane)
            self.assertTrue(wait_for(lambda: "↺ back" in screen(pp)), screen(pp))
            self.assertIn("› agentwin", screen(pp))
            self.t.run("send-keys", "-t", pp, "Escape")
            self.t.run("send-keys", "-t", pp, "Escape")
            self.assertTrue(wait_for(lambda: not picker_pane()), "picker did not close")
        finally:
            for line in self.t.run("list-windows", "-a", "-F", "#{window_id} #{@ainav_window}").splitlines():
                if line.endswith(" 1"):
                    self.t.run("kill-window", "-t", line.split()[0], check=False)
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()

    def test_last_jumps_back_to_previous_agent(self):
        client = self.attach("home")
        try:
            tty = wait_for(lambda: (self.t.clients() or [None])[0])
            self.assertTrue(tty, "client did not attach")
            home_pane = self.t.run("display", "-p", "-t", "home:", "#{pane_id}").strip()
            where = lambda: self.t.client_format(tty, "#{pane_id}").strip()
            self.t.jump(tty, *self.t.run("display", "-p", "-t", self.pane, "#{session_id} #{window_id}").split(),
                        self.pane)
            self.assertTrue(wait_for(lambda: where() == self.pane))
            self.run_cli("seen")  # what the plugin's hooks do on every switch
            self.t.run("switch-client", "-c", tty, "-t", "home")
            self.assertTrue(wait_for(lambda: where() == home_pane))
            self.run_cli("seen")
            self.run_cli("last", "--client", tty, "--pane", home_pane)
            self.assertTrue(wait_for(lambda: where() == self.pane), where())
            # the only agent: from its own pane there's nowhere earlier to go, so it stays put
            self.run_cli("last", "--client", tty, "--pane", self.pane)
            time.sleep(0.3)
            self.assertEqual(where(), self.pane)
        finally:
            self.t.run("switch-client", "-c", tty, "-t", "home", check=False)
            self.run_cli("seen")  # leave "on screen" as the other tests expect it
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()

    def test_open_uses_clients_session_for_linked_window(self):
        # link work's agent window into "home" too, then open from that pane as a client of "home"
        self.t.run("link-window", "-s", "work:agentwin", "-t", "home:")
        client = self.attach("home")
        try:
            tty = wait_for(lambda: (self.t.clients() or [None])[0])
            self.t.run("select-window", "-t", "home:agentwin")
            self.run_cli("open", "--client", tty, "--pane", self.pane)
            wins = self.t.run("list-windows", "-a", "-F", "#{session_name} #{@ainav_window}")
            self.assertIn("home 1", wins.splitlines())
            self.assertNotIn("work 1", wins.splitlines())
        finally:
            for line in self.t.run("list-windows", "-a", "-F", "#{window_id} #{@ainav_window}").splitlines():
                if line.endswith(" 1"):
                    self.t.run("kill-window", "-t", line.split()[0], check=False)
            self.t.run("unlink-window", "-t", "home:agentwin", check=False)
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()

    def set_status(self, status):
        path = os.path.join(self.sessions, f"{self.agent_pid}.json")
        with open(path) as f:
            d = json.load(f)
        d.update(status=status, statusUpdatedAt=int(time.time() * 1000))
        with open(path + ".tmp", "w") as f:
            json.dump(d, f)
        os.replace(path + ".tmp", path)

    def test_watcher_notifies_and_restarts(self):
        log = os.path.join(tempfile.mkdtemp(), "events")
        state_dir = tempfile.mkdtemp()
        for k, v in (("@ainav-notify", "none"), ("@ainav-notify-delay", "0"),
                     ("@ainav-notify-command", f'echo "$AINAV_EVENT $AINAV_SESSION_ID" >> {log}')):
            self.t.run("set", "-g", k, v)
        bin_ = os.path.join(HERE, "..", "bin", "tmux-ai-nav")
        start = [bin_, "-L", SOCK, "--sessions-dir", self.sessions, "--state-dir", state_dir, "watch", "--start"]
        server = self.t.server_pid()
        lock = os.path.join(state_dir, f"watch-{server}.lock")

        def watcher_pid():
            try:
                with open(lock) as f:
                    pid = int(f.read() or 0)
                os.kill(pid, 0)
                return pid
            except (OSError, ValueError):
                return None
        # the watcher the plugin tests started (it runs with notifications off too) would
        # deliver these events as well
        subprocess.run([bin_, "-L", SOCK, "watch", "--stop"], check=True, env=self.env)
        try:
            subprocess.run(start, check=True, env=self.env)
            first = wait_for(watcher_pid)
            self.assertTrue(first, "watcher did not start")
            subprocess.run(start, check=True, env=self.env)  # re-sourcing the config: replaced, not doubled
            second = wait_for(lambda: (watcher_pid() or first) != first and watcher_pid())
            self.assertTrue(second, "watcher was not replaced")
            self.assertFalse(wait_for(lambda: not os.path.exists(f"/proc/{first}") or
                                      subprocess.run(["kill", "-0", str(first)], capture_output=True).returncode,
                                      timeout=3) is None)
            time.sleep(1.0)  # let it take its first snapshot
            self.set_status("busy")
            time.sleep(1.0)
            self.set_status("idle")
            got = wait_for(lambda: os.path.exists(log) and open(log).read().strip(), timeout=6)
            self.assertEqual(got, "done test-session")
            self.set_status("waiting")
            got = wait_for(lambda: open(log).read().count("\n") >= 2 and open(log).read(), timeout=6)
            self.assertIn("waiting test-session", got or "")
        finally:
            pid = watcher_pid()
            if pid:
                os.kill(pid, 15)
            self.set_status("idle")
            for k in ("@ainav-notify", "@ainav-notify-delay", "@ainav-notify-command"):
                self.t.run("set", "-gu", k, check=False)

    def attach(self, session):
        return subprocess.Popen(pty_command(f"tmux -L {SOCK} attach -t {session}"),
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=dict(self.env, TERM="xterm-256color"))

    def test_jump_switches_attached_client(self):
        # attach a real client to "home" through a pty
        client = subprocess.Popen(pty_command(f"tmux -L {SOCK} attach -t home"),
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env=dict(self.env, TERM="xterm-256color"))
        try:
            tty = wait_for(lambda: (self.t.clients() or [None])[0])
            self.assertTrue(tty, "client did not attach")
            # give the target session a different current window and pane, so the jump must change both
            self.t.run("split-window", "-t", self.pane)
            self.t.run("new-window", "-t", "work:")
            sid, wid = self.t.run("display", "-p", "-t", self.pane, "#{session_id} #{window_id}").split()
            self.t.jump(tty, sid, wid, self.pane)
            now = wait_for(lambda: self.t.client_format(tty, "#{session_name} #{pane_id}").strip()
                           == f"work {self.pane}")
            self.assertTrue(now, self.t.client_format(tty, "#{session_name} #{pane_id}"))
        finally:
            client.terminate()
            client.wait(timeout=5)
            client.stdin.close()


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class ResumeIntegration(unittest.TestCase):
    """The watcher records a running agent; after the tmux server dies, a new server lists it
    as asleep and `resume` brings it back in a new window of a recreated session."""

    def setUp(self):
        self.sock = f"ainav-resume-{os.getpid()}-{self._testMethodName[5:20]}"
        tmp = self.tmp = tempfile.mkdtemp()
        self.config = os.path.join(tmp, "claude")
        self.work = os.path.join(tmp, "my project")
        self.bin = os.path.join(tmp, "bin")
        self.log = os.path.join(tmp, "resumed")
        for d in (os.path.join(self.config, "sessions"), os.path.join(self.config, "projects", "p"), self.work,
                  self.bin):
            os.makedirs(d)
        # a fake `claude` for the resume command to run
        with open(os.path.join(self.bin, "claude"), "w") as f:
            f.write(f'#!/bin/sh\necho "$PWD $*" > {shlex.quote(self.log)}\nexec sleep 600\n')
        os.chmod(os.path.join(self.bin, "claude"), 0o755)
        self.sid = "0f6c1e2a-resume-test"
        with open(os.path.join(self.config, "projects", "p", f"{self.sid}.jsonl"), "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "hello"}}) + "\n")
        self.state_dir = os.path.join(tmp, "state")
        self.env = dict(os.environ, CLAUDE_CONFIG_DIR=self.config, XDG_CACHE_HOME=os.path.join(tmp, "cache"),
                        PATH=self.bin + os.pathsep + os.environ.get("PATH", ""), SHELL="/bin/sh")
        self.env.pop("TMUX", None)

    def tearDown(self):
        kill_server(self.sock, self.env)
        stash.rmtree(self.tmp)

    def tmux(self, *args):
        return subprocess.run(["tmux", "-L", self.sock, *args], capture_output=True, text=True,
                              env=self.env).stdout

    def cli(self, *args):
        bin_ = os.path.join(HERE, "..", "bin", "tmux-ai-nav")
        return subprocess.run([bin_, "-L", self.sock, "--state-dir", self.state_dir, *args], capture_output=True,
                              text=True, env=self.env)

    def start_server(self):
        subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "home"],
                       check=True, env=self.env)
        self.tmux("set", "-g", "default-shell", "/bin/sh")

    def roster(self):
        try:
            with open(os.path.join(self.state_dir, "roster.json")) as f:
                return json.load(f)["sessions"]
        except (OSError, ValueError, KeyError):
            return {}

    def test_recorded_then_resumed_after_server_restart(self):
        self.start_server()
        self.tmux("new-session", "-d", "-s", "work", "-n", "api", "-c", self.work)
        self.tmux("send-keys", "-t", "work:api", "exec sleep 600 & wait", "Enter")
        shell = int(self.tmux("display", "-p", "-t", "work:api", "#{pane_pid}").strip())

        def child():
            out = subprocess.run(["pgrep", "-P", str(shell), "sleep"], capture_output=True, text=True).stdout
            return int(out.split()[0]) if out.split() else None
        pid = wait_for(child)
        self.assertTrue(pid)
        with open(os.path.join(self.config, "sessions", f"{pid}.json"), "w") as f:
            json.dump({"pid": pid, "sessionId": self.sid, "cwd": self.work, "status": "idle",
                       "procStart": proc.snapshot().info(pid)[1], "pidDomain": proc.pid_domain(),
                       "kind": "interactive"}, f)
        self.cli("watch", "--start")
        key = f"claude:{self.sid}"
        rec = wait_for(lambda: self.roster().get(key), timeout=15)
        self.assertTrue(rec, "the watcher didn't record the session")
        self.assertEqual((rec["state"], rec["tmux_session"], rec["window_name"], rec["cwd"]),
                         ("live", "work", "api", self.work))
        os.kill(pid, 15)
        self.tmux("kill-server")
        wait_for(lambda: subprocess.run(["tmux", "-L", self.sock, "ls"], capture_output=True,
                                        env=self.env).returncode != 0)

        self.start_server()
        out = self.cli("asleep", "--json")
        rows = json.loads(out.stdout)
        self.assertEqual([(r["id"], r["state"]) for r in rows], [(self.sid, "stopped")])
        r = self.cli("resume", self.sid[:8])
        self.assertEqual(r.returncode, 0, r.stderr)
        got = wait_for(lambda: os.path.exists(self.log) and open(self.log).read().strip(), timeout=5)
        self.assertEqual(got, f"{self.work} --resume {self.sid}")
        windows = self.tmux("list-windows", "-t", "work", "-F", "#{window_name}").split()
        self.assertIn("api", windows)
        self.assertTrue(self.roster()[key]["resuming_at"])
        self.cli("forget", self.sid)
        self.assertNotIn(key, self.roster())

    def fake_agent(self):
        """A `sleep` under the shell of work:api with a Claude session file: (pid)."""
        self.tmux("new-session", "-d", "-s", "work", "-n", "api", "-c", self.work)
        self.tmux("send-keys", "-t", "work:api", "exec sleep 600 & wait", "Enter")
        shell = int(self.tmux("display", "-p", "-t", "work:api", "#{pane_pid}").strip())

        def child():
            out = subprocess.run(["pgrep", "-P", str(shell), "sleep"], capture_output=True, text=True).stdout
            return int(out.split()[0]) if out.split() else None
        pid = wait_for(child)
        self.assertTrue(pid)
        with open(os.path.join(self.config, "sessions", f"{pid}.json"), "w") as f:
            json.dump({"pid": pid, "sessionId": self.sid, "cwd": self.work, "status": "idle",
                       "procStart": proc.snapshot().info(pid)[1], "pidDomain": proc.pid_domain(),
                       "kind": "interactive"}, f)
        return pid

    def test_hibernate_then_resume_from_the_backup(self):
        self.env["XDG_DATA_HOME"] = os.path.join(os.path.dirname(self.config), "data")
        self.start_server()
        pid = self.fake_agent()
        pane = self.tmux("display", "-p", "-t", "work:api", "#{pane_id}").strip()
        r = self.cli("hibernate", "--pane", pane)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(wait_for(lambda: os.path.exists(f"/proc/{pid}") and
                                  subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode == 0,
                                  timeout=0.2))
        rec = self.roster()[f"claude:{self.sid}"]
        self.assertEqual(rec["state"], "hibernated")
        self.assertTrue(glob.glob(os.path.join(rec["stash"], "g-*", "manifest.json")))
        # Claude's cleanup removes the transcript; resuming puts it back first
        transcript = rec["files"]
        os.remove(transcript)
        r = self.cli("resume", self.sid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(transcript))
        got = wait_for(lambda: os.path.exists(self.log) and open(self.log).read().strip(), timeout=5)
        self.assertEqual(got, f"{self.work} --resume {self.sid}")
