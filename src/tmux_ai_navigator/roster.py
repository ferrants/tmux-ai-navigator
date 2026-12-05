"""The roster: every agent session seen running in a tmux pane, kept after it stops, so
sessions that were running when tmux stopped (a reboot, `tmux kill-server`) can be resumed.

~/.local/state/tmux-ai-navigator/roster.json:
  servers[key]       tmux servers that have reported, key "<socket>|<pid>|<start time>":
                     {socket, pid, proc_start, last_scan}
  sessions["kind:id"] one record per agent session:
    kind, id, cwd, title, files (the transcript, rollout or session folder resume needs),
    server (key), tmux_session, window_name, window_index, pid, first_seen, last_seen,
    state:  live        running in a pane of `server` when last looked
            exited      it went away while its tmux server kept running: the user quit it
            stopped     its tmux server went away while it was running (or within a minute of it)
            hibernated  stopped from the picker on purpose, its files copied (stash.py)
    gone_at   when a scan first missed it; ended_at  when it stopped running
    resuming_at  when the picker last started it again (until it's seen running)
    hibernating_at  set while it's being hibernated: if that's interrupted, it still ends up
                 hibernated rather than exited
    stash     where its files were copied, if it was ever hibernated (kept until forgotten)

The notification watcher (one per tmux server) updates it every few seconds; only sessions
whose id is certain (agents.Agent.verified) are recorded. An agent that disappears gets
`gone_at`, and becomes `exited` once its server has kept scanning for GONE_GRACE_S. A server
that dies first leaves its records live; whoever reads the roster next sees that server's
process is gone and calls them `stopped`. At shutdown agents often exit a moment before
tmux does, which is what the grace period is for.
"""
import fcntl
import json
import os
import time
from contextlib import contextmanager
from urllib.parse import unquote

from . import codex, grok, stash as stashmod, transcript
from . import proc as procmod

ROSTER_S = 5.0          # how often the watcher records what's running
GONE_GRACE_S = 60.0     # missing this long while tmux kept running = the user quit it
WRITE_EVERY_S = 60.0    # rewrite at least this often even if nothing changed (last_seen)
EXITED_KEEP_S = 7 * 86400
MAX_EXITED = 200
MAX_STOPPED = 200
ASLEEP = ("stopped", "hibernated")
HIBERNATE_MARK_S = 120.0  # how long a hibernation in progress may take before its mark expires
RESUME_GUARD_S = 60.0   # a resume started this recently is still starting: don't launch another


def key(kind, session_id):
    return f"{kind}:{session_id}"


class Roster:
    def __init__(self, directory):
        self.dir = directory
        self.path = os.path.join(directory, "roster.json")
        self.lock_path = os.path.join(directory, "roster.lock")

    def read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        for k in ("servers", "sessions"):
            if not isinstance(d.get(k), dict):
                d[k] = {}
        d["sessions"] = {k: v for k, v in d["sessions"].items() if valid(v)}
        return d

    @contextmanager
    def update(self):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            d = self.read()
            yield d
            tmp = f"{self.path}.{os.getpid()}.tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, self.path)


def valid(r):
    return (isinstance(r, dict) and isinstance(r.get("kind"), str) and isinstance(r.get("id"), str)
            and r["id"] and isinstance(r.get("state"), str))


# ---- tmux servers ------------------------------------------------------------------------------

def this_server(tmux, table):
    """{key, socket, pid, proc_start} of the server `tmux` talks to, or None if it can't tell."""
    out = tmux.run("display", "-p", "#{socket_path}|#{pid}|#{start_time}", check=False).strip()
    parts = out.split("|")
    if len(parts) != 3 or not parts[1].isdigit():
        return None
    pid = int(parts[1])
    info = table.info(pid)
    return {"key": out, "socket": parts[0], "pid": pid, "proc_start": info[1] if info else ""}


def server_alive(rec, table):
    """Is that tmux server still running? Its pid must be alive and be the same process
    (pids get reused, and after a reboot every pid is somebody else's)."""
    pid = rec.get("pid")
    if not isinstance(pid, int):
        return False
    info = table.info(pid)
    if not info:
        return False
    return not rec.get("proc_start") or info[1] == rec["proc_start"]


# ---- recording what runs -------------------------------------------------------------------------

def files_for(kind, session_id):
    """The file or folder resuming this session needs, if we know where it is."""
    if kind == "claude":
        return transcript.find(session_id)
    if kind == "codex":
        return codex._rollouts.get(session_id)
    if kind == "grok":
        return grok._dirs.get(session_id)
    return None


def cwd_for(a, files):
    """The folder to resume in. grok keeps each session under its url-encoded folder, which
    is exact; the others record the folder they were started in."""
    if a.kind == "grok" and files:
        return unquote(os.path.basename(os.path.dirname(files.rstrip(os.sep)))) or a.cwd
    return a.cwd


def observed(agents):
    """{key: record fields} for the agents worth recording: in tmux, with a certain id and
    something on disk to resume from."""
    out = {}
    for a in agents:
        if not (a.verified and a.in_tmux) or a.asleep:
            continue
        files = files_for(a.kind, a.session_id)
        if not files:
            continue  # never prompted: nothing to resume
        out[key(a.kind, a.session_id)] = {
            "kind": a.kind, "id": a.session_id, "cwd": cwd_for(a, files), "title": a.title, "files": files,
            "tmux_session": a.tmux_session or "", "window_name": a.window_label,
            "window_index": a.window_index, "pid": a.pid}
    return out


def signature(seen):
    return sorted((k, v["title"], v["tmux_session"], v["window_name"], v["window_index"], v["pid"])
                  for k, v in seen.items())


def observe(d, server, seen, failed=(), now=None):
    """Record one scan of `server`, taken at `now`: `seen` from observed(), failed: kinds whose
    lookup failed (their sessions are neither added nor counted as gone)."""
    now = now or time.time()
    srv = {k: server[k] for k in ("socket", "pid", "proc_start")}
    srv["last_scan"] = now
    d["servers"][server["key"]] = srv
    sessions = d["sessions"]
    for k, fields in seen.items():
        r = sessions.get(k)
        if r and max(r.get("ended_at") or 0, r.get("hibernating_at") or 0) > now:
            continue  # it was hibernated after this scan looked: the scan is out of date
        upsert(d, server, k, fields, now)
    for k, r in sessions.items():
        if r["state"] != "live" or r.get("server") != server["key"] or k in seen or r["kind"] in failed:
            continue
        if not r.get("gone_at"):
            r["gone_at"] = now
        elif now - r["gone_at"] >= GONE_GRACE_S:
            r["state"], r["ended_at"] = ("hibernated" if r.get("hibernating_at") else "exited"), r["gone_at"]


def upsert(d, server, k, fields, now=None):
    """Record one session as running now."""
    now = now or time.time()
    r = d["sessions"].get(k)
    if not r:
        r = d["sessions"][k] = {"first_seen": now}
    r.update(fields)
    # a hibernation in progress keeps its mark while the agent shuts down; hibernate.py clears
    # it when it's done or gives up, and an old mark (that run was killed) expires
    mark = r.get("hibernating_at")
    keep = isinstance(mark, (int, float)) and now - mark < HIBERNATE_MARK_S
    r.update(state="live", server=server["key"], last_seen=now, gone_at=None, ended_at=None,
             resuming_at=None, hibernating_at=mark if keep else None)
    return r


def settle(d, table, now=None):
    """Live records of tmux servers that are gone become `stopped`; dead servers are forgotten;
    old `exited` records are dropped. Returns the dropped records (their stashes can go)."""
    now = now or time.time()
    dead = {k for k, s in d["servers"].items() if not (isinstance(s, dict) and server_alive(s, table))}
    for r in d["sessions"].values():
        if r["state"] == "live" and (r.get("server") in dead or r.get("server") not in d["servers"]):
            r["state"] = "hibernated" if r.get("hibernating_at") else "stopped"
            r["ended_at"] = r.get("gone_at") or r.get("last_seen") or now
    for k in dead:
        del d["servers"][k]
    kept = prune(d["sessions"], now)
    dropped = [r for k, r in d["sessions"].items() if k not in kept]
    d["sessions"] = kept
    return dropped


def prune(sessions, now):
    def newest(state, limit, keep_s=None):
        rs = sorted(((k, r) for k, r in sessions.items() if r["state"] == state),
                    key=lambda kr: -(kr[1].get("ended_at") or 0))
        return {k for k, r in rs[:limit] if keep_s is None or now - (r.get("ended_at") or 0) < keep_s}

    keep = newest("exited", MAX_EXITED, EXITED_KEEP_S) | newest("stopped", MAX_STOPPED)
    return {k: r for k, r in sessions.items() if r["state"] not in ("exited", "stopped") or k in keep}


def asleep(d, live_ids=()):
    """Records that can be resumed (stopped or hibernated), newest first; sessions running
    again somewhere (live_ids) are left out."""
    rs = [r for r in d["sessions"].values() if r["state"] in ASLEEP and r["id"] not in live_ids]
    return sorted(rs, key=lambda r: -(r.get("ended_at") or 0))


def resumable(r):
    """Why the session can't be resumed, or "" if it can (from its stash, if need be)."""
    if not (r.get("files") and os.path.exists(r["files"])) and not (r.get("stash") and stashmod.has_main(r)):
        return "its conversation file is gone"
    if not (r.get("cwd") and os.path.isdir(r["cwd"])):
        return f"its folder is gone: {r.get('cwd') or '?'}"
    return ""


def mark_resuming(d, k, now=None):
    r = d["sessions"].get(k)
    if r:
        r["resuming_at"] = now or time.time()


def reserve(d, k, now=None):
    """Claim a record for resuming (call under the roster lock, with the time taken there):
    (why not, or "" if it's ours to launch, the reservation time for release())."""
    now = now or time.time()
    r = d["sessions"].get(k)
    if not r:
        return "it's no longer in the list", None
    at = r.get("resuming_at")
    # a reservation a little in the future is another caller's clock; far off, a clock reset
    if isinstance(at, (int, float)) and -RESUME_GUARD_S < now - at < RESUME_GUARD_S:
        return f"it's already starting (resumed {max(0, int(now - at))}s ago); try again in a minute if it didn't", None
    r["resuming_at"] = now
    return "", now


def release(d, k, at):
    """Undo reserve() after a launch that failed."""
    r = d["sessions"].get(k)
    if r and r.get("resuming_at") == at:
        r["resuming_at"] = None


def forget(d, k):
    """Drop a record and its stash."""
    r = d["sessions"].pop(k, None)
    if r and r.get("stash"):
        stashmod.remove(r["kind"], r["id"])
    return r is not None


def hibernated(d, k, stash_path, now=None):
    r = d["sessions"].get(k)
    if r:
        r.update(state="hibernated", ended_at=now or time.time(), stash=stash_path, hibernating_at=None,
                 gone_at=None)


class Recorder:
    """The watcher's part: scan every ROSTER_S, write when something changed."""

    def __init__(self, disc, roster, clock=time.time):
        self.disc, self.roster, self.clock = disc, roster, clock
        self.server = None
        self._at = 0.0
        self._written = 0.0
        self._sig = None
        self._pending = False  # records waiting out the grace period

    def step(self):
        now = self.clock()
        if now - self._at < ROSTER_S:
            return False
        self._at = now
        table = procmod.snapshot(self.disc.proc)
        if self.server is None:
            self.server = this_server(self.disc.tmux, table)
            if self.server is None:
                return False
            self._sig = None
        try:
            agents = self.disc.agents(record_seen=False, strict=True)
        except Exception:
            return False  # a failed scan says nothing about what stopped
        seen = observed(agents)
        sig = signature(seen)
        if sig == self._sig and not self._pending and now - self._written < WRITE_EVERY_S:
            return False
        with self.roster.update() as d:
            observe(d, self.server, seen, self.disc.failed, now)
            for r in settle(d, table, now):
                if r.get("stash"):
                    stashmod.remove(r["kind"], r["id"])
            self._pending = any(r["state"] == "live" and r.get("gone_at") and r.get("server") == self.server["key"]
                                for r in d["sessions"].values())
        self._sig, self._written = sig, now
        return True


# ---- for the picker --------------------------------------------------------------------------------

def to_agent(r):
    """An Agent row for a record that isn't running (Agent.asleep holds the record)."""
    from .agents import Agent
    if r.get("files"):  # so the preview can find the conversation of a session that isn't running
        if r["kind"] == "codex":
            codex._rollouts.setdefault(r["id"], r["files"])
        elif r["kind"] == "grok":
            grok._dirs.setdefault(r["id"], r["files"])
    if r.get("stash"):
        r = dict(r, stash_size=stashmod.size(r["kind"], r["id"]))
    cwd = r.get("cwd") or ""
    idx = r.get("window_index")
    return Agent(kind=r["kind"], pid=0, session_id=r["id"], name=os.path.basename(cwd) or r["id"][:8], cwd=cwd,
                 status="asleep", since=r.get("ended_at"), tmux_session=r.get("tmux_session") or None,
                 window_index=idx if isinstance(idx, int) else None, window_name=r.get("window_name") or "",
                 title=r.get("title") or os.path.basename(cwd) or r["id"][:8], asleep=r)


def load_asleep(roster, live_ids=(), table=None):
    """Agents to offer for resuming. Settles the records in memory only (whoever writes next
    makes it stick), so opening the picker right after a reboot already shows them."""
    d = roster.read()
    settle(d, table or procmod.snapshot())
    return [to_agent(r) for r in asleep(d, live_ids)]
