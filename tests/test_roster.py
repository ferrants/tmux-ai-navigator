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
        # the flags go before the resume option, never between it and the id
        self.assertEqual(resume.command(r, "--dangerously-skip-permissions"),
                         "cd -- '/home/me/my app' && claude --dangerously-skip-permissions --resume abc-1")
        self.assertEqual(resume.command(dict(r, kind="grok"), "--model x"),
                         "cd -- '/home/me/my app' && grok --model x --resume abc-1")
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


class StashTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.base = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": os.path.join(self.home, "claude"),
                                                "GROK_HOME": os.path.join(self.home, "grok")})
        self.env.start()
        self.addCleanup(self.env.stop)
        proj = os.path.join(self.home, "claude", "projects", "-w")
        os.makedirs(os.path.join(proj, "s1", "subagents"))
        self.main = os.path.join(proj, "s1.jsonl")
        with open(self.main, "w") as f:
            f.write("line\n" * 100)
        with open(os.path.join(proj, "s1", "subagents", "a.jsonl"), "w") as f:
            f.write("sub\n")
        self.rec = {"kind": "claude", "id": "s1", "cwd": "/w", "files": self.main}

    def test_save_and_restore_what_was_removed(self):
        from tmux_ai_navigator import stash
        stash.save(self.rec, self.base)
        self.assertEqual(sorted(os.listdir(stash.current("claude", "s1", self.base))),
                         ["0-s1.jsonl", "1-s1", "manifest.json"])
        self.assertGreater(stash.size("claude", "s1", self.base), 500)
        self.assertTrue(stash.has_main(self.rec, self.base))
        import shutil
        os.remove(self.main)
        shutil.rmtree(self.main[:-6])
        done, notes = stash.restore(self.rec, self.base)
        self.assertEqual(set(done), {os.path.join(self.main[:-6], "subagents", "a.jsonl"), self.main})
        self.assertTrue(os.path.exists(os.path.join(self.main[:-6], "subagents", "a.jsonl")))
        # an existing file is never overwritten; a smaller one is reported
        with open(self.main, "w") as f:
            f.write("short\n")
        done, notes = stash.restore(self.rec, self.base)
        self.assertEqual(done, [])
        self.assertIn("smaller", notes[0])
        with open(self.main) as f:
            self.assertEqual(f.read(), "short\n")
        # cleanup took a file inside a folder that's still there
        os.remove(os.path.join(self.main[:-6], "subagents", "a.jsonl"))
        done, _ = stash.restore(self.rec, self.base)
        self.assertEqual(done, [os.path.join(self.main[:-6], "subagents", "a.jsonl")])
        self.assertEqual([n for n in os.listdir(os.path.join(self.main[:-6], "subagents"))], ["a.jsonl"])
        # a folder that comes back gets its old permissions; a linked folder isn't written through
        import shutil as sh
        side = self.main[:-6]
        os.chmod(os.path.join(side, "subagents"), 0o700)
        stash.save(self.rec, self.base)
        sh.rmtree(side)
        stash.restore(self.rec, self.base)
        self.assertEqual(os.stat(os.path.join(side, "subagents")).st_mode & 0o777, 0o700)
        os.chmod(os.path.join(side, "subagents"), 0o500)  # read-only: still restored, mode last
        stash.save(self.rec, self.base)
        os.chmod(os.path.join(side, "subagents"), 0o700)
        sh.rmtree(side)
        stash.restore(self.rec, self.base)
        self.assertTrue(os.path.exists(os.path.join(side, "subagents", "a.jsonl")))
        self.assertEqual(os.stat(os.path.join(side, "subagents")).st_mode & 0o777, 0o500)
        os.chmod(os.path.join(side, "subagents"), 0o700)
        os.remove(self.main)
        with mock.patch.object(os, "link", side_effect=PermissionError("no hard links")):
            with mock.patch.object(stash.shutil, "copyfileobj", side_effect=OSError("disk full")):
                with self.assertRaises(stash.StashError):
                    stash.restore(self.rec, self.base)
            self.assertFalse(os.path.exists(self.main))  # nothing half-written left behind
            done, _ = stash.restore(self.rec, self.base)  # falls back to an exclusive create
        self.assertEqual(done, [self.main])
        with open(self.main) as f:
            self.assertEqual(f.read(), "short\n")
        elsewhere = tempfile.mkdtemp()
        sh.rmtree(os.path.join(side, "subagents"))
        os.symlink(elsewhere, os.path.join(side, "subagents"))
        done, notes = stash.restore(self.rec, self.base)
        self.assertEqual((done, os.listdir(elsewhere)), ([], []))
        self.assertIn("isn't a plain folder", notes[0])
        stash.remove("claude", "s1", self.base)
        self.assertIsNone(stash.manifest("claude", "s1", self.base))

    def test_refuses_files_outside_the_agents_folder_and_symlinks(self):
        from tmux_ai_navigator import stash
        outside = os.path.join(tempfile.mkdtemp(), "s1.jsonl")
        open(outside, "w").close()
        with self.assertRaises(stash.StashError):
            stash.save(dict(self.rec, files=outside), self.base)
        link = os.path.join(os.path.dirname(self.main), "s2.jsonl")
        os.symlink(outside, link)
        with self.assertRaises(stash.StashError):
            stash.save(dict(self.rec, id="s2", files=link), self.base)
        with self.assertRaises(stash.StashError):
            stash.save(dict(self.rec, id="../x"), self.base)
        with self.assertRaises(stash.StashError):
            stash.save(dict(self.rec, files=self.main + ".gone"), self.base)

    def test_a_new_copy_replaces_the_old_one(self):
        from tmux_ai_navigator import stash
        dest = stash.save(self.rec, self.base, now=1)
        first = stash.current("claude", "s1", self.base)
        os.makedirs(os.path.join(dest, "g-99999999999999999999.tmp"))  # a copy that is being made
        with open(self.main, "a") as f:
            f.write("more\n")
        stash.save(self.rec, self.base, now=2)
        self.assertEqual(stash.manifest("claude", "s1", self.base)["stashed_at"], 2)
        self.assertFalse(os.path.exists(first))
        self.assertEqual(len(os.listdir(dest)), 2)  # the new copy, and the one still in progress
        # a newer folder without a manifest (cut short) doesn't count
        os.makedirs(os.path.join(dest, "g-99999999999999999998"))
        self.assertEqual(stash.manifest("claude", "s1", self.base)["stashed_at"], 2)

    def test_resumable_from_the_stash(self):
        with mock.patch.object(roster.stashmod, "has_main", lambda r: True):
            self.assertEqual(roster.resumable(dict(self.rec, files="/gone", cwd=self.home, stash="x")), "")
        self.assertIn("gone", roster.resumable(dict(self.rec, files="/gone", cwd=self.home)))


class HibernateRosterTests(unittest.TestCase):
    def setUp(self):
        self.d = {"servers": {}, "sessions": {}}

    def test_interrupted_hibernation_still_ends_asleep(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        self.d["sessions"]["claude:s1"]["hibernating_at"] = 101
        roster.observe(self.d, SERVER, {}, now=105)
        roster.observe(self.d, SERVER, {}, now=105 + roster.GONE_GRACE_S)
        self.assertEqual(self.d["sessions"]["claude:s1"]["state"], "hibernated")
        d = {"servers": {}, "sessions": {}}
        roster.observe(d, SERVER, seen(agent("s1")), now=100)
        d["sessions"]["claude:s1"]["hibernating_at"] = 101
        roster.settle(d, Table({}), now=110)  # tmux went down too
        self.assertEqual(d["sessions"]["claude:s1"]["state"], "hibernated")

    def test_the_mark_survives_scans_while_it_shuts_down(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        self.d["sessions"]["claude:s1"]["hibernating_at"] = 101
        roster.observe(self.d, SERVER, seen(agent("s1")), now=103)  # still exiting
        self.assertEqual(self.d["sessions"]["claude:s1"]["hibernating_at"], 101)
        roster.observe(self.d, SERVER, seen(agent("s1")), now=101 + roster.HIBERNATE_MARK_S)  # long dead run
        self.assertIsNone(self.d["sessions"]["claude:s1"]["hibernating_at"])

    def test_a_scan_from_before_the_hibernation_is_ignored(self):
        roster.observe(self.d, SERVER, seen(agent("s1")), now=100)
        roster.hibernated(self.d, "claude:s1", "/stash/s1", now=110)
        roster.observe(self.d, SERVER, seen(agent("s1")), now=108)  # listed before it stopped
        r = self.d["sessions"]["claude:s1"]
        self.assertEqual((r["state"], r["stash"]), ("hibernated", "/stash/s1"))
        roster.observe(self.d, SERVER, seen(agent("s1")), now=120)  # resumed by hand
        self.assertEqual((r["state"], r["stash"]), ("live", "/stash/s1"))

    def test_hibernated_records_are_kept_and_forget_drops_the_stash(self):
        self.d["sessions"]["claude:h"] = {"kind": "claude", "id": "h", "state": "hibernated", "ended_at": 0,
                                          "stash": "/x"}
        self.d["sessions"]["claude:e"] = {"kind": "claude", "id": "e", "state": "exited", "ended_at": 0,
                                          "stash": "/y"}
        dropped = roster.settle(self.d, Table({}), now=10 ** 9)
        self.assertEqual([r["id"] for r in dropped], ["e"])
        self.assertIn("claude:h", self.d["sessions"])
        with mock.patch.object(roster.stashmod, "remove") as rm:
            self.assertTrue(roster.forget(self.d, "claude:h"))
        rm.assert_called_once_with("claude", "h")


class HibernateTests(unittest.TestCase):
    def setUp(self):
        self.procdir = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.procdir, "42"))
        with open(os.path.join(self.procdir, "42", "stat"), "w") as f:
            f.write("42 (claude) S 1 " + " ".join(["0"] * 17) + " 555 0 0\n")

    def disc(self, *found):
        class Disc:
            proc = self.procdir
            tmux = None
            failed = set()

            def agents(self, record_seen=True, strict=False):
                return list(found)
        return Disc()

    def test_refusals(self):
        from tmux_ai_navigator import hibernate
        t = Table({42: "555"})
        with mock.patch.object(roster, "files_for", lambda kind, sid: "/f"):
            self.assertEqual(hibernate.check(agent("s1"), t), "")
            self.assertIn("working", hibernate.check(Agent(**dict(vars(agent("s1")), status="busy")), t))
            self.assertIn("waiting", hibernate.check(Agent(**dict(vars(agent("s1")), status="waiting")), t))
            self.assertIn("guess", hibernate.check(agent("s1", verified=False), t))
            self.assertIn("tmux", hibernate.check(agent("s1", pane=None), t))
            self.assertIn("shells", hibernate.check(agent("s1", shells=[{"pid": 9}]), t))
        with mock.patch.object(roster, "files_for", lambda kind, sid: None):
            self.assertIn("saved", hibernate.check(agent("s1"), t))

    def test_hibernate_stashes_stops_and_records(self):
        from tmux_ai_navigator import hibernate
        rost = roster.Roster(tempfile.mkdtemp())
        killed = []

        def kill(pid, sig):
            killed.append((pid, sig))
            os.remove(os.path.join(self.procdir, "42", "stat"))  # it exits

        saves = []
        with mock.patch.object(roster, "files_for", lambda kind, sid: "/f"), \
                mock.patch.object(roster, "this_server", lambda tmux, table: SERVER), \
                mock.patch.object(hibernate.stash, "save", lambda rec: saves.append(rec["state"]) or "/stash/s1"):
            title = hibernate.hibernate(self.disc(agent("s1")), rost, 42, "s1", kill=kill)
        self.assertEqual(title, "Fix it")
        self.assertEqual(killed, [(42, 15)])
        self.assertEqual(saves, ["live", "hibernated"])  # a safety copy, then the final one
        r = rost.read()["sessions"]["claude:s1"]
        self.assertEqual((r["state"], r["stash"], r["hibernating_at"]), ("hibernated", "/stash/s1", None))

    def test_not_stopped_if_it_got_busy_during_the_copy(self):
        from tmux_ai_navigator import hibernate
        rost = roster.Roster(tempfile.mkdtemp())
        a = agent("s1")
        disc = self.disc(a)

        def save(rec):
            a.status = "busy"  # a prompt came in while copying
            return "/stash/s1"
        with mock.patch.object(roster, "files_for", lambda kind, sid: "/f"), \
                mock.patch.object(roster, "this_server", lambda tmux, table: SERVER), \
                mock.patch.object(hibernate.stash, "save", save):
            with self.assertRaises(hibernate.HibernateError) as e:
                hibernate.hibernate(disc, rost, 42, "s1", kill=lambda p, s: self.fail("killed"))
        self.assertIn("working", str(e.exception))
        r = rost.read()["sessions"]["claude:s1"]
        self.assertEqual((r["state"], r["hibernating_at"], r["stash"]), ("live", None, "/stash/s1"))

    def test_an_agent_that_wont_stop_is_left_running(self):
        from tmux_ai_navigator import hibernate
        rost = roster.Roster(tempfile.mkdtemp())
        with mock.patch.object(roster, "files_for", lambda kind, sid: "/f"), \
                mock.patch.object(roster, "this_server", lambda tmux, table: SERVER), \
                mock.patch.object(hibernate.stash, "save", lambda rec: "/stash/s1"):
            with self.assertRaises(hibernate.HibernateError) as e:
                hibernate.hibernate(self.disc(agent("s1")), rost, 42, "s1", kill=lambda p, s: None, timeout=0.3)
            self.assertIn("didn't stop", str(e.exception))
            r = rost.read()["sessions"]["claude:s1"]
            self.assertEqual((r["state"], r["hibernating_at"]), ("live", None))
            with self.assertRaises(hibernate.HibernateError):  # gone, or a different session now
                hibernate.hibernate(self.disc(agent("s2")), rost, 42, "s1", kill=lambda p, s: None)
