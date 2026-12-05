"""Hibernate: stop an idle agent to free its memory, keeping it in the asleep tab to resume.

1. Check, from a fresh look at the processes, that it's still the same idle agent: same pid
   and process start, same session, certain session id, nothing running in the background.
2. Copy its conversation files (stash.py), so the agent's cleanup can't remove them.
3. Mark the record `hibernating`, so that if anything stops halfway it still ends up asleep.
4. SIGTERM the agent and wait for it to exit. Claude, grok and Codex all exit on SIGTERM with
   the conversation saved (Claude and grok print how to resume it). No SIGKILL: an agent
   that doesn't exit is left running and the mark is undone.
5. Copy the files again (now final) and mark the record hibernated.

The pane stays open, at the shell prompt the agent was started from.
"""
import os
import signal
import time

from . import proc as procmod
from . import roster, stash

STOP_WAIT_S = 10.0


class HibernateError(Exception):
    pass


def check(a, table):
    """Why this agent can't be hibernated now, or ""."""
    if a.asleep:
        return "it isn't running"
    if not a.verified:
        return "which conversation it has is only a guess"
    if not a.in_tmux:
        return "it isn't in tmux"
    if a.status != "idle":
        label = {"busy": "working", "waiting": "waiting for you", "shell": "running a background shell"}
        return f"it's {label.get(a.status, a.status)}"
    if a.shells:
        return "it has background shells running"
    if a.kind == "grok" and table.children(a.pid):
        return "it has processes running"
    if not roster.files_for(a.kind, a.session_id):
        return "it hasn't saved a conversation yet"
    return ""


def wait_exit(pid, token, proc, timeout=STOP_WAIT_S, sleep=time.sleep):
    end = time.time() + timeout
    while time.time() < end:
        info = procmod.snapshot(proc).info(pid)
        if not info or info[1] != token:
            return True
        sleep(0.2)
    return False


def hibernate(disc, rost, pid, session_id, kill=os.kill, timeout=STOP_WAIT_S):
    """Hibernate the agent (pid, session id); returns its title. Raises HibernateError."""
    found = disc.agents(record_seen=False, strict=True)
    a = next((x for x in found if x.pid == pid and x.session_id == session_id), None)
    if not a:
        raise HibernateError("it's no longer running")
    table = procmod.snapshot(disc.proc)
    why = check(a, table)
    if why:
        raise HibernateError(f"not hibernating {a.title}: {why}")
    info = table.info(pid)
    if not info:
        raise HibernateError("it's no longer running")
    token = info[1]
    seen = roster.observed([a])
    k = roster.key(a.kind, a.session_id)
    rec = seen.get(k)
    if not rec:
        raise HibernateError(f"not hibernating {a.title}: it can't be recorded for resuming")
    server = roster.this_server(disc.tmux, table)
    if not server:
        raise HibernateError("can't tell which tmux server this is")
    try:
        safety = stash.save(dict(rec, state="live"))  # a safety copy before stopping it
    except stash.StashError as e:
        raise HibernateError(f"not hibernating {a.title}: {e}")
    with rost.update() as d:
        r = roster.upsert(d, server, k, rec)
        r["hibernating_at"], r["stash"] = time.time(), safety

    def unmark():
        with rost.update() as d:
            if k in d["sessions"]:
                d["sessions"][k]["hibernating_at"] = None

    # last look, after the copy: still the same idle agent with the same conversation?
    try:
        again = next((x for x in disc.agents(record_seen=False, strict=True)
                      if x.pid == pid and x.session_id == session_id), None)
        table = procmod.snapshot(disc.proc)
        why = check(again, table) if again else "it's no longer running, or switched conversations"
        info = table.info(pid)
        if not why and not (info and info[1] == token):
            why = "it's no longer the same process"
    except Exception as e:  # tmux busy: don't stop anything on a guess
        why = f"couldn't look again ({e})"
    if why:
        unmark()
        raise HibernateError(f"not hibernating {a.title}: {why}")
    try:
        kill(pid, signal.SIGTERM)
        stopped = wait_exit(pid, token, disc.proc, timeout)
    except OSError:
        stopped = not procmod.snapshot(disc.proc).info(pid)
    if not stopped:
        unmark()
        raise HibernateError(f"{a.title} didn't stop within {int(timeout)}s; it's still running")
    try:
        path = stash.save(dict(rec, state="hibernated"))
    except stash.StashError:
        path = safety  # the safety copy from before stays
    with rost.update() as d:
        roster.hibernated(d, k, path)
    return a.title
