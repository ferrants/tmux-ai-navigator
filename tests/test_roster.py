"""The roster (sessions seen running, kept after tmux stops) and resuming them."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from tmux_ai_navigator import codex, notify, resume, roster  # noqa: E402
from tmux_ai_navigator.agents import Agent  # noqa: E402
from tmux_ai_navigator.cli import find_record  # noqa: E402
from tmux_ai_navigator.tmux import SEP  # noqa: E402
from tmux_ai_navigator.ui import build_asleep  # noqa: E402

SERVER = {"key": "/tmp/tmux-1/default|500|1000", "socket": "/tmp/tmux-1/default", "pid": 500, "proc_start": "77"}


class Table:
    """A process table: pid -> start token."""

    def __init__(self, procs):
        self.procs = procs

    def info(self, pid):
        return (1, self.procs[pid]) if pid in self.procs else None


def agent(sid, kind="claude", verified=True, pane="%1", **kw):
    a = Agent(kind=kind, pid=kw.pop("pid", 42), session_id=sid, name="x", cwd=kw.pop("cwd", "/w"), status="idle",
              since=0.0, pane_id=pane, tmux_session=kw.pop("tmux_session", "work"), window_index=2,
              window_name=kw.pop("window_name", "api"), title=kw.pop("title", "Fix it"), verified=verified, **kw)
    return a


def seen(*agents):
    with mock.patch.object(roster, "files_for", lambda kind, sid: f"/files/{sid}"):
        return roster.observed(agents)


class ObserveTests(unittest.TestCase):
    def setUp(self):
        self.d = {"servers": {}, "sessions": {}}
        self.alive = Table({500: "77"})

    def rec(self, sid="s1", kind="claude"):
        return self.d["sessions"][roster.key(kind, sid)]

    def test_only_certain_sessions_in_tmux_with_files(self):
        got = seen(agent("s1"), agent("guess", kind="codex", verified=False), agent("loose", pane=None))
        self.assertEqual(list(got), ["claude:s1"])
        with mock.patch.object(roster, "files_for", lambda kind, sid: None):
            self.assertEqual(roster.observed([agent("s1")]), {})  # never prompted: nothing to resume
        self.assertEqual(got["claude:s1"]["window_name"], "api")
        # placeholder window names aren't worth restoring
        self.assertEqual(seen(agent("s2", window_name="bash"))["claude:s2"]["window_name"], "")

    def test_grok_folder_comes_from_its_session_dir(self):
        a = agent("g1", kind="grok", cwd="/pane/path")
        with mock.patch.object(roster, "files_for", lambda kind, sid: "/h/sessions/%2Fhome%2Fme%2Fapp/g1"):
            self.assertEqual(roster.observed([a])["grok:g1"]["cwd"], "/home/me/app")

    def test_quit_while_tmux_runs_is_exited(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        self.assertEqual(self.rec()["state"], "live")
        roster.observe(self.d, SERVER, {}, now=105)
        self.assertEqual((self.rec()["state"], self.rec()["gone_at"]), ("live", 105))
        roster.observe(self.d, SERVER, {}, now=105 + roster.GONE_GRACE_S)
        self.assertEqual((self.rec()["state"], self.rec()["ended_at"]), ("exited", 105))
        roster.settle(self.d, self.alive, now=200)
        self.assertEqual(roster.asleep(self.d), [])

    def test_shutdown_race_counts_as_stopped(self):
        # at shutdown the agent goes first, tmux a few seconds later
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        roster.observe(self.d, SERVER, {}, now=105)
        roster.settle(self.d, Table({}), now=110)
        self.assertEqual((self.rec()["state"], self.rec()["ended_at"]), ("stopped", 105))
        self.assertEqual(self.d["servers"], {})
        self.assertEqual([r["id"] for r in roster.asleep(self.d)], ["s1"])

    def test_server_killed_with_its_watcher(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        roster.settle(self.d, Table({500: "99"}), now=500)  # pid reused by another process
        self.assertEqual((self.rec()["state"], self.rec()["ended_at"]), ("stopped", 100))

    def test_another_live_server_is_left_alone(self):
        other = dict(SERVER, key="/tmp/tmux-1/other|600|1", pid=600, proc_start="5")
        roster.observe(self.d, other, seen(agent("s2")), now=100)
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        for t in range(1, 5):
            roster.observe(self.d, SERVER, seen(agent("s1")), now=100 + t * 60)
        roster.settle(self.d, Table({500: "77", 600: "5"}), now=400)
        self.assertEqual(self.rec("s2")["state"], "live")  # only its own server can call it gone

    def test_failed_lookup_is_not_gone(self):
        roster.observe(self.d, SERVER, seen(agent("c1", kind="codex")), now=100)
        for t in (105, 300):
            roster.observe(self.d, SERVER, {}, failed={"codex"}, now=t)
        self.assertEqual((self.rec("c1", "codex")["state"], self.rec("c1", "codex").get("gone_at")), ("live", None))

    def test_resumed_session_is_live_again(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        roster.settle(self.d, Table({}), now=110)
        roster.mark_resuming(self.d, "claude:s1", now=120)
        self.assertEqual(self.rec()["resuming_at"], 120)
        roster.observe(self.d, SERVER, seen(agent("s1", pid=43)), now=125)
        r = self.rec()
        self.assertEqual((r["state"], r["resuming_at"], r["ended_at"], r["pid"]), ("live", None, None, 43))

    def test_session_id_change_under_one_process(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        roster.observe(self.d, SERVER, seen(agent("s2")), now=105)  # /clear: same pid, new id
        roster.observe(self.d, SERVER, seen(agent("s2")), now=200)
        self.assertEqual((self.rec("s1")["state"], self.rec("s2")["state"]), ("exited", "live"))

    def test_pruning(self):
        day = 86400
        for i in range(3):
            self.d["sessions"][f"claude:e{i}"] = {"kind": "claude", "id": f"e{i}", "state": "exited",
                                                  "ended_at": 1000 * day - i * 4 * day}
        with mock.patch.object(roster, "MAX_STOPPED", 2):
            for i in range(3):
                self.d["sessions"][f"claude:t{i}"] = {"kind": "claude", "id": f"t{i}", "state": "stopped",
                                                      "ended_at": 1000 * day - i * 100 * day}
            self.d["sessions"]["claude:h"] = {"kind": "claude", "id": "h", "state": "hibernated", "ended_at": 0}
            roster.settle(self.d, self.alive, now=1000 * day)
        self.assertEqual(sorted(self.d["sessions"]), ["claude:e0", "claude:e1", "claude:h", "claude:t0", "claude:t1"])

    def test_reserve_blocks_a_second_launch(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        roster.settle(self.d, Table({}), now=110)
        self.assertEqual(roster.reserve(self.d, "claude:s1", now=200), ("", 200))
        self.assertIn("already starting", roster.reserve(self.d, "claude:s1", now=210)[0])
        self.assertIn("already starting", roster.reserve(self.d, "claude:s1", now=199)[0])  # clocks disagree
        roster.release(self.d, "claude:s1", 200)  # the launch failed
        self.assertEqual(roster.reserve(self.d, "claude:s1", now=215), ("", 215))
        self.assertEqual(roster.reserve(self.d, "claude:s1", now=215 + roster.RESUME_GUARD_S)[0], "")
        self.assertIn("no longer", roster.reserve(self.d, "claude:nope", now=300)[0])
        self.assertEqual(roster.reserve(self.d, "claude:s1", now=10)[0], "")  # the clock was set back

    def test_asleep_skips_running_and_sorts_newest_first(self):
        for sid, at in (("a", 10), ("b", 30), ("c", 20)):
            self.d["sessions"][f"claude:{sid}"] = {"kind": "claude", "id": sid, "state": "stopped", "ended_at": at}
        self.assertEqual([r["id"] for r in roster.asleep(self.d, live_ids={"c"})], ["b", "a"])

    def test_file_round_trip_and_garbage(self):
        r = roster.Roster(tempfile.mkdtemp())
        with r.update() as d:
            roster.observe(d, SERVER, seen(agent("s1")), now=100)
            d["sessions"]["bad"] = {"kind": 1}
        self.assertEqual(list(r.read()["sessions"]), ["claude:s1"])
        with open(r.path, "w") as f:
            f.write("[1, 2")
        self.assertEqual(r.read(), {"servers": {}, "sessions": {}})

    def test_resumable(self):
        d = tempfile.mkdtemp()
        f = os.path.join(d, "t.jsonl")
        open(f, "w").close()
        self.assertEqual(roster.resumable({"files": f, "cwd": d}), "")
        self.assertIn("conversation file", roster.resumable({"files": f + "x", "cwd": d}))
        self.assertIn("folder", roster.resumable({"files": f, "cwd": d + "/gone"}))

    def test_find_record(self):
        d = {"sessions": {"claude:abc1": {"id": "abc1"}, "claude:abd2": {"id": "abd2"}, "codex:ab": {"id": "ab"}}}
        self.assertEqual(find_record(d, "abc")["id"], "abc1")
        self.assertIsNone(find_record(d, "abx"))
        self.assertEqual(find_record(d, "ab")["id"], "ab")   # exact beats prefix
        self.assertIsNone(find_record({"sessions": {"x:a1": {"id": "a1"}, "y:a2": {"id": "a2"}}}, "a"))


class RecorderTests(unittest.TestCase):
    def test_writes_on_change_and_skips_failed_scans(self):
        procdir = tempfile.mkdtemp()

        class Disc:
            proc = procdir
            failed = set()
            tmux = None
            fail = False
            found = [agent("s1")]

            def agents(self, record_seen=True, strict=False):
                if self.fail:
                    raise RuntimeError("tmux busy")
                return self.found

        disc, now = Disc(), [1000.0]
        rost = roster.Roster(tempfile.mkdtemp())
        rec = roster.Recorder(disc, rost, clock=lambda: now[0])
        with mock.patch.object(roster, "this_server", lambda tmux, table: SERVER), \
                mock.patch.object(roster, "files_for", lambda kind, sid: f"/files/{sid}"), \
                mock.patch.object(roster, "server_alive", lambda rec, table: True):
            self.assertTrue(rec.step())
            now[0] += 1
            self.assertFalse(rec.step())          # too soon
            now[0] += roster.ROSTER_S
            self.assertFalse(rec.step())          # nothing changed
            disc.fail = True
            disc.found = []
            now[0] += roster.ROSTER_S
            self.assertFalse(rec.step())          # a failed scan says nothing
            self.assertEqual(rost.read()["sessions"]["claude:s1"]["state"], "live")
            disc.fail = False
            now[0] += roster.ROSTER_S
            self.assertTrue(rec.step())           # gone: gone_at set
            for _ in range(int(roster.GONE_GRACE_S / roster.ROSTER_S) + 1):
                now[0] += roster.ROSTER_S
                rec.step()                         # keeps writing while it waits out the grace
            self.assertEqual(rost.read()["sessions"]["claude:s1"]["state"], "exited")


class WatcherTests(unittest.TestCase):
    def test_notify_off_still_watches_but_sends_nothing(self):
        files = [{"pid": 1, "sessionId": "a", "status": "busy"}]

        class Files:
            def read(self):
                return files

        class Disc:
            tmux = None
            files = Files()

            def agents(self, record_seen=True, strict=False):
                return [agent("a", pid=1)]

        sent, now = [], [100.0]
        w = notify.Watcher(Disc(), deliver_fn=lambda t, a, k, o: sent.append(k), clock=lambda: now[0])
        w._opts_at = 1e18
        w.opts = dict(w.opts, notify="off")
        w.step()
        files[0]["status"] = "idle"
        w.step()
        now[0] += 5
        w.step()
        self.assertEqual(sent, [])
        # turned off while a notification was waiting out its delay: it's dropped
        w.opts = dict(w.opts, notify="tmux")
        files[0]["status"] = "busy"
        w.step()
        files[0]["status"] = "idle"
        w.step()
        self.assertTrue(w.pending)
        w.opts = dict(w.opts, notify="off")
        now[0] += 5
        w.step()
        self.assertEqual((sent, w.pending), ([], {}))


class FakeTmux:
    def __init__(self, sessions=()):
        self.sessions = sessions
        self.calls = []

    def run(self, *args, check=True):
        self.calls.append(args)
        if args[0] == "list-sessions":
            return "".join(f"{sid}{SEP}{name}\n" for sid, name in self.sessions)
        if args[0] in ("new-window", "new-session"):
            return SEP.join(["$9", "@9", "%9"]) + "\n"
        return ""


class ResumeTests(unittest.TestCase):
    def test_commands(self):
        r = {"kind": "claude", "id": "abc-1", "cwd": "/home/me/my app"}
        self.assertEqual(resume.command(r), "cd -- '/home/me/my app' && claude --resume abc-1")
        self.assertEqual(resume.command(dict(r, kind="codex"), "--search"),
                         "cd -- '/home/me/my app' && codex resume --search abc-1")
        self.assertEqual(resume.command(dict(r, kind="grok", id="x;rm")),
                         "cd -- '/home/me/my app' && grok --resume 'x;rm'")
        with self.assertRaises(ValueError):
            resume.command(dict(r, kind="other"))

    def test_launch_into_existing_or_new_session(self):
        r = {"kind": "claude", "id": "s1", "cwd": "/w", "tmux_session": "work", "window_name": "api"}
        t = FakeTmux([("$1", "home"), ("$3", "work")])
        self.assertEqual(resume.launch(t, r), ("$9", "@9", "%9"))
        new = next(c for c in t.calls if c[0] == "new-window")
        self.assertEqual(new[:7], ("new-window", "-t", "$3:", "-c", "/w", "-n", "api"))
        self.assertIn(("send-keys", "-t", "%9", "-l", "cd -- /w && claude --resume s1"), t.calls)
        self.assertEqual(t.calls[-1], ("send-keys", "-t", "%9", "Enter"))
        t = FakeTmux([("$1", "home")])
        resume.launch(t, dict(r, window_name=""))
        new = next(c for c in t.calls if c[0] == "new-session")
        self.assertEqual(new[:7], ("new-session", "-d", "-s", "work", "-c", "/w", "-P"))


class CodexCertaintyTests(unittest.TestCase):
    def test_only_unambiguous_matches_are_sure(self):
        threads = [{"id": "named", "name": "Fix login", "cwd": "/w", "updated": 100.0},
                   {"id": "resumed", "name": None, "cwd": "/w", "updated": 50.0},
                   {"id": "solo", "name": None, "cwd": "/solo", "updated": 300.0},
                   {"id": "x1", "name": None, "cwd": "/two", "updated": 300.0},
                   {"id": "x2", "name": None, "cwd": "/two", "updated": 310.0}]
        sessions = [{"pid": 1, "start": 0, "cwd": "/w", "name": "Fix login", "resume": ""},
                    {"pid": 2, "start": 0, "cwd": "/w", "name": "", "resume": "resumed"},
                    {"pid": 3, "start": 200, "cwd": "/solo", "name": "", "resume": ""},
                    {"pid": 4, "start": 200, "cwd": "/two", "name": "", "resume": ""},
                    {"pid": 5, "start": 250, "cwd": "/two", "name": "", "resume": ""}]
        sure = set()
        got = codex.match(sessions, threads, sure)
        self.assertEqual(len(got), 5)
        self.assertEqual(sure, {1, 2})  # by folder and time it's a guess, even with one candidate


class RunningElsewhereTests(unittest.TestCase):
    def test_codex_and_grok_outside_tmux(self):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "self"))  # looks like /proc
        for pid, comm, argv in ((10, "codex", ["codex", "resume", "0199a1b2-0000-7000-8000-000000000001"]),
                                (11, "grok", ["grok"])):
            os.makedirs(os.path.join(root, str(pid)))
            with open(os.path.join(root, str(pid), "stat"), "w") as f:
                f.write(f"{pid} ({comm}) S 1 " + " ".join(["0"] * 17) + " 555 0 0\n")
            with open(os.path.join(root, str(pid), "comm"), "w") as f:
                f.write(comm + "\n")
            with open(os.path.join(root, str(pid), "cmdline"), "w") as f:
                f.write("\0".join(argv) + "\0")
        home = tempfile.mkdtemp()
        with open(os.path.join(home, "active_sessions.json"), "w") as f:
            f.write('[{"session_id": "g1", "pid": 11, "pid_start": 555}]')
        with mock.patch.dict(os.environ, {"GROK_HOME": home}):
            self.assertEqual(resume.running_elsewhere({"kind": "grok", "id": "g1"}, root), 11)
            with open(os.path.join(home, "active_sessions.json"), "w") as f:  # pid reused since
                f.write('[{"session_id": "g1", "pid": 11, "pid_start": 554}]')
            self.assertIsNone(resume.running_elsewhere({"kind": "grok", "id": "g1"}, root))
            self.assertIsNone(resume.running_elsewhere({"kind": "grok", "id": "g2"}, root))
        self.assertEqual(resume.running_elsewhere({"kind": "codex", "id": "0199a1b2-0000-7000-8000-000000000001"},
                                                  root), 10)
        self.assertIsNone(resume.running_elsewhere({"kind": "codex", "id": "other"}, root))


class AsleepItemsTests(unittest.TestCase):
    def test_groups(self):
        mk = lambda sid, state, at, resuming=None: Agent(  # noqa: E731
            kind="claude", pid=0, session_id=sid, name=sid, cwd="/w", status="asleep", since=at, title=f"title-{sid}",
            asleep={"state": state, "ended_at": at, "resuming_at": resuming})
        items, shown = build_asleep([mk("a", "stopped", 10), mk("b", "hibernated", 20), mk("c", "stopped", 30),
                                     mk("d", "stopped", 5, resuming=990)], "", now=1000)
        self.assertEqual([(i[0], i[1] if i[0] == "header" else i[1].session_id) for i in items],
                         [("header", "resuming"), ("agent", "d"), ("header", "stopped"), ("agent", "c"),
                          ("agent", "a"), ("header", "hibernated"), ("agent", "b")])
        items, _ = build_asleep([mk("a", "stopped", 10), mk("c", "stopped", 30)], "title-c", now=1000)
        self.assertEqual([i[1].session_id for i in items if i[0] == "agent"], ["c"])


if __name__ == "__main__":
    unittest.main()
