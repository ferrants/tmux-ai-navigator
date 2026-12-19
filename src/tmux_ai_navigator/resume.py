"""Start a session that isn't running again, in a new tmux window.

The window opens in the tmux session the agent was in (created if it's gone) and in the
agent's folder, and the resume command is typed into its shell, so leaving the agent leaves
you at a prompt like any window you started yourself. Extra flags per agent come from tmux
options, e.g. `set -g @ainav-resume-claude-flags '--dangerously-skip-permissions'`.
"""
import shlex

from . import codex, grok
from . import proc as procmod
from .tmux import SEP, TmuxError

# (before the user's flags, after them): the id goes right after the resume option, so the
# flags can't come between them (`claude --resume --flag <id>` would resume "--flag")
COMMANDS = {"claude": (["claude"], ["--resume"]), "codex": (["codex", "resume"], []),
            "grok": (["grok"], ["--resume"])}
FLAG_OPTIONS = {k: f"@ainav-resume-{k}-flags" for k in COMMANDS}


def command(rec, flags=""):
    """The line typed into the new window's shell."""
    base = COMMANDS.get(rec["kind"])
    if not base:
        raise ValueError(f"don't know how to resume a {rec['kind']} session")
    before, after = base
    parts = [shlex.quote(p) for p in before]
    if flags.strip():
        parts.append(flags.strip())  # the user's own option, as they wrote it
    parts += [shlex.quote(p) for p in after + [rec["id"]]]
    return f"cd -- {shlex.quote(rec['cwd'])} && " + " ".join(parts)


def running_elsewhere(rec, proc=procmod.PROC):
    """pid of a Codex or grok process (in tmux or not) that already has this session open,
    else None. (Claude's are found from its session files, which cover every process.)"""
    table = procmod.snapshot(proc)
    if rec["kind"] == "grok":
        # matched as discovery does: grok's registry by pid and start, else its open files
        registry = grok.ActiveSessions()
        for pid, _, _ in procmod.processes_matching(grok.is_name, proc):
            info = table.info(pid)
            if not info:
                continue
            found = registry.lookup(pid, info[1], procmod.start_epoch(info[1], proc))
            sid = found[0] if found else grok.open_session(pid, proc)
            if sid == rec["id"]:
                return pid
    elif rec["kind"] == "codex":
        # only `codex resume <id>` says which conversation it has (not its picker or --last)
        for pid, argv in procmod.processes_named("codex", proc):
            if codex.resume_id(argv) == rec["id"] and table.info(pid):
                return pid
    return None


def find_session(tmux, name):
    """Session id of the tmux session called `name`, or None."""
    if not name:
        return None
    out = tmux.run("list-sessions", "-F", f"#{{session_id}}{SEP}#{{session_name}}", check=False)
    for line in out.splitlines():
        sid, _, n = line.partition(SEP)
        if n == name:
            return sid
    return None


def open_window(tmux, rec, fallback_session=None):
    """A new window for the record: (session id, window id, pane id)."""
    fmt = SEP.join(["#{session_id}", "#{window_id}", "#{pane_id}"])
    name = ["-n", rec["window_name"]] if rec.get("window_name") else []
    sid = find_session(tmux, rec.get("tmux_session"))
    if sid:
        out = tmux.run("new-window", "-t", f"{sid}:", "-c", rec["cwd"], *name, "-P", "-F", fmt)
    elif rec.get("tmux_session"):
        out = tmux.run("new-session", "-d", "-s", rec["tmux_session"], "-c", rec["cwd"], *name, "-P", "-F", fmt)
    elif fallback_session:
        out = tmux.run("new-window", "-t", f"{fallback_session}:", "-c", rec["cwd"], *name, "-P", "-F", fmt)
    else:
        raise TmuxError("no tmux session to open it in")
    parts = out.strip().split(SEP)
    if len(parts) != 3:
        raise TmuxError(f"unexpected reply from tmux: {out.strip()!r}")
    return tuple(parts)


def launch(tmux, rec, flags="", fallback_session=None):
    """Open the window and type the resume command; returns (session id, window id, pane id)."""
    line = command(rec, flags)
    sid, wid, pane = open_window(tmux, rec, fallback_session)
    tmux.run("send-keys", "-t", pane, "-l", line)
    tmux.run("send-keys", "-t", pane, "Enter")
    return sid, wid, pane
