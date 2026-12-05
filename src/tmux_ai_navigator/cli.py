"""tmux-ai-nav: find and jump to AI coding agent sessions running in tmux.

  tmux-ai-nav open --client TTY --pane PANE   open (or close) the picker window; used by the key binding
  tmux-ai-nav ui [--client TTY] [--origin W]  run the picker in the current terminal
  tmux-ai-nav list [--json] [--all]            print the agents found
  tmux-ai-nav seen                             record which panes are on screen (tmux hooks)
  tmux-ai-nav later --pane PANE                toggle the "later" flag on the agent in PANE
  tmux-ai-nav pin --pane PANE                  pin or unpin the agent in PANE (top of the picker)
  tmux-ai-nav last --client TTY --pane PANE    jump to the agent pane you were on before this one
  tmux-ai-nav watch [--start|--stop]           notify when agents finish or need you
  tmux-ai-nav asleep [--json]                  sessions that stopped with tmux, ready to resume
  tmux-ai-nav resume ID [--client TTY]         resume one in a new tmux window (id or its start)
  tmux-ai-nav forget ID                        drop one from the asleep list (and its backup)
  tmux-ai-nav hibernate --pane PANE            stop the idle agent in PANE, keeping it to resume
  tmux-ai-nav watch --test done|waiting        send a sample notification with your settings
  tmux-ai-nav demo                             run the picker on made-up sessions
"""
import argparse
import json
import locale
import os
import shlex
import subprocess
import sys
import time
from dataclasses import asdict

from . import hibernate, resume, roster, state, stash, views
from . import proc as procmod
from .agents import Discovery, fmt_age, fmt_bytes, sort_agents
from .extras import Extras
from .state import State
from .tmux import SEP, Tmux, TmuxError, from_env

WINDOW_FLAG = "@ainav_window"
ORIGIN_OPT = "@ainav_origin"


def make_tmux(args):
    if args.socket_path or args.socket_name:
        return Tmux(socket_name=args.socket_name, socket_path=args.socket_path)
    return from_env()


def server_flags(args):
    if args.socket_path:
        return ["-S", args.socket_path]
    if args.socket_name:
        return ["-L", args.socket_name]
    return []


def discovery(args, tmux=None, with_extras=False):
    tmux = tmux or make_tmux(args)
    extras = None
    if with_extras:
        command = args.extras if args.extras is not None else tmux_option(tmux, "@ainav-extras")
        try:
            interval = float(tmux_option(tmux, "@ainav-extras-interval") or 5)
        except ValueError:
            interval = 5.0
        extras = Extras(command or None, interval)
    return Discovery(tmux, args.sessions_dir, state_store=State(args.state_dir), extras=extras)


def tmux_options(tmux, names):
    try:
        got = tmux.options(names)
    except Exception:
        got = {}
    return {n: (got.get(n) or "").strip() for n in names}


def tmux_option(tmux, name):
    try:
        return tmux.options([name])[name].strip()
    except Exception:  # no server: options simply aren't set
        return ""


def is_on(value):
    return value.strip().lower() in ("on", "yes", "true", "1")


def cmd_list(args):
    disc = discovery(args, with_extras=True)
    disc.memory = args.memory
    agents = sort_agents(disc.agents(include_untracked=args.all, record_seen=False), args.sort)
    if args.json:
        print(json.dumps([dict(asdict(a), location=a.location) for a in agents], indent=2))
        return 0
    for a in agents:
        cols = [a.state_label + (",later" if a.later else "") + (",pinned" if a.pinned else ""), fmt_age(a.age()), a.title,
                a.tag, a.location, a.pane_id or "", a.branch, a.cwd]
        if args.memory:
            cols += [fmt_bytes(a.memory["rss"]) if a.memory else "", fmt_bytes(a.memory["tree"]) if a.memory else ""]
        print("\t".join(cols))
    return 0


def self_command():
    """Command line that re-runs this program from tmux, whether installed or run from a checkout."""
    src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [sys.executable, "-c",
            f"import sys; sys.path.insert(0, {src!r}); from tmux_ai_navigator.cli import main; sys.exit(main())"]


def ui_command(args, session_id, pane, session_name="", cwd=""):
    cmd = self_command() + server_flags(args)
    if args.sessions_dir:
        cmd += ["--sessions-dir", args.sessions_dir]
    if args.state_dir:
        cmd += ["--state-dir", args.state_dir]
    if args.extras is not None:
        cmd += ["--extras", args.extras]
    cmd += ["ui", "--here", pane, "--session", session_id]
    if session_name:
        cmd += ["--session-name", session_name]
    if cwd:
        cmd += ["--cwd", cwd]
    if args.client:
        cmd += ["--client", args.client]
    return cmd


def cmd_open(args):
    """Open the picker for the client that pressed the key: in a popup (tmux 3.2+, --popup),
    or in a temporary window, which pressing the key again inside closes."""
    tmux = make_tmux(args)
    pane = args.pane
    fmt = SEP.join(["#{session_id}", "#{window_id}", f"#{{{WINDOW_FLAG}}}", "#{pane_id}", "#{session_name}",
                    "#{pane_current_path}"])
    # Prefer the client's view: a pane in a window linked into several sessions doesn't say
    # which session the user is looking at.
    info = tmux.client_format(args.client, fmt).strip() if args.client else ""
    if not info:
        info = tmux.run("display", "-p", "-t", pane, fmt).strip()
    session_id, window_id, is_picker, pane, session_name, cwd = (info.split(SEP) + ["", "", "", pane, "", ""])[:6]
    opener = (session_name, cwd)  # where the picker opens from: its "session" and "project" tabs
    if args.popup:
        # display-popup doesn't expand formats in its command, hence this detour through
        # run-shell and us; it returns when the popup closes, so don't wait for it
        width, _, height = args.popup.partition("x")
        popup = tmux.base + ["display-popup", "-E", "-w", width or "90%", "-h", height or "85%"]
        if args.client:
            popup += ["-c", args.client]
        subprocess.Popen(popup + [" ".join(shlex.quote(c) for c in ui_command(args, session_id, pane, *opener))],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return 0
    if is_picker == "1":
        # pressed inside the picker: close it and go back
        origin = tmux.run("show", "-wqv", "-t", window_id, ORIGIN_OPT, check=False).strip()
        if origin:
            tmux.run("select-window", "-t", origin, check=False)
        tmux.run("kill-window", "-t", window_id, check=False)
        return 0
    # a picker left open in this session (e.g. user switched away): replace it
    for line in tmux.run("list-windows", "-t", session_id, "-F", f"#{{window_id}} #{{{WINDOW_FLAG}}}", check=False).splitlines():
        wid, _, flag = line.partition(" ")
        if flag == "1":
            tmux.run("kill-window", "-t", wid, check=False)
    cmd = ui_command(args, session_id, pane, *opener) + ["--origin", window_id]
    new = tmux.run("new-window", "-t", f"{session_id}:", "-n", "agents", "-P", "-F", "#{window_id}",
                   " ".join(shlex.quote(c) for c in cmd)).strip()
    tmux.run("set", "-w", "-t", new, WINDOW_FLAG, "1", check=False)
    tmux.run("set", "-w", "-t", new, ORIGIN_OPT, window_id, check=False)
    tmux.run("set", "-w", "-t", new, "remain-on-exit", "off", check=False)
    return 0


def cmd_ui(args):
    from .ui import pick

    locale.setlocale(locale.LC_ALL, "")
    tmux = make_tmux(args)
    disc = discovery(args, tmux, with_extras=True)
    current, name, cwd = args.session, args.session_name, args.cwd
    if args.here and not (current and name and cwd):
        info = tmux.run("display", "-p", "-t", args.here,
                        SEP.join(["#{session_id}", "#{session_name}", "#{pane_current_path}"]), check=False)
        found = (info.strip().split(SEP) + ["", "", ""])[:3]
        current, name, cwd = current or found[0] or None, name or found[1], cwd or found[2]
    opts = tmux_options(tmux, ["@ainav-resume", "@ainav-default-tab", "@ainav-memory"])
    disc.memory = is_on(opts["@ainav-memory"])
    back = None
    try:
        back = views.load_back(disc.state.read(), disc.server(), views.resume_window(opts["@ainav-resume"] or None))
        back = back if views.worth_restoring(back) else None
    except Exception:  # no server or unreadable state: just open fresh
        pass
    rost = roster.Roster(disc.state.dir)

    def forget(a):
        with rost.update() as d:
            roster.forget(d, roster.key(a.kind, a.session_id))

    def hib(a):
        try:
            return f"hibernated: {hibernate.hibernate(disc, rost, a.pid, a.session_id)}"
        except (hibernate.HibernateError, TmuxError) as e:
            return str(e)

    choice, view = pick(lambda: disc.agents(current_session=current), here_pane=args.here,
                        toggle_later=disc.toggle_later, toggle_pin=disc.toggle_pin,
                        warning=lambda: disc.extras.error,
                        previous=lambda agents: getattr(previous_agent(disc, args.client, args.here, agents),
                                                        "pane_id", None),
                        scopes=views.opener_scopes(current, name, cwd), back=back,
                        default_tab=opts["@ainav-default-tab"] or "all", memory=disc.memory,
                        asleep=lambda: roster.load_asleep(rost), forget=forget, resumable=roster.resumable,
                        hibernate=hib)
    if choice is None:
        if args.origin:
            tmux.run("select-window", "-t", args.origin, check=False)
        return 0
    client = args.client
    if client and client not in tmux.clients():
        client = None  # the client that opened us is gone; fall back to tmux's notion of current
    if choice.asleep:
        rc = resume_session(tmux, disc, rost, choice.asleep, client, current)
        if rc and args.origin:
            tmux.run("select-window", "-t", args.origin, check=False)
        return rc
    try:
        tmux.jump(client, choice.tmux_session_id, choice.window_id, choice.pane_id)
    except TmuxError as e:
        tmux.run("display-message", f"tmux-ai-nav: can't jump to {choice.title}: {e}", check=False)
        if args.origin:
            tmux.run("select-window", "-t", args.origin, check=False)
        return 1
    seen_now(disc, extra=[choice.pane_id])
    if view:
        with disc.state.update() as d:
            views.save_back(d, disc.server(), view)
    return 0


def resume_session(tmux, disc, rost, rec, client, fallback_session=None, cli=False):
    """Resume a roster record in a new window and switch to it; if it's running already,
    just switch there. Problems go to tmux's message line (or stderr, from the command line)."""
    running = next((a for a in disc.agents(record_seen=False, include_untracked=True)
                    if a.session_id == rec["id"]), None)
    try:
        if running and running.in_tmux:
            tmux.jump(client, running.tmux_session_id, running.window_id, running.pane_id)
            return 0
        name = rec.get("title") or rec["id"]
        pid = running.pid if running else resume.running_elsewhere(rec)
        if pid:
            raise TmuxError(f"{name} is already running outside this tmux (pid {pid})")
        why = roster.resumable(rec)
        if why:
            raise TmuxError(f"can't resume {name}: {why}")
        notes = []
        if rec.get("stash"):
            try:
                _, notes = stash.restore(rec)  # what the agent's cleanup removed meanwhile
            except stash.StashError as e:
                raise TmuxError(f"can't resume {name}: {e}")
        flags = tmux_option(tmux, resume.FLAG_OPTIONS.get(rec["kind"], ""))
        k = roster.key(rec["kind"], rec["id"])
        with rost.update() as d:
            why, at = roster.reserve(d, k)
        if why:
            raise TmuxError(f"not resuming {name}: {why}")
        try:
            sid, wid, pane = resume.launch(tmux, rec, flags, fallback_session)
        except (TmuxError, ValueError):
            with rost.update() as d:
                roster.release(d, k, at)
            raise
        try:
            tmux.jump(client, sid, wid, pane)
        except TmuxError:  # no client to switch (e.g. run from a script): it's open, that's enough
            if cli:
                print(f"resumed in {rec.get('tmux_session') or sid} ({pane})")
        for n in notes:
            if cli:
                print(f"tmux-ai-nav: {n}", file=sys.stderr)
            else:
                tmux.run("display-message", f"tmux-ai-nav: {n}", check=False)
    except (TmuxError, ValueError) as e:
        if cli:
            print(f"tmux-ai-nav: {e}", file=sys.stderr)
        else:
            tmux.run("display-message", f"tmux-ai-nav: {e}", check=False)
        return 1
    return 0


def find_record(d, ident):
    """The record whose session id is `ident` or starts with it (unique), else None."""
    hits = [r for r in d["sessions"].values() if r["id"] == ident]
    if not hits:
        hits = [r for r in d["sessions"].values() if r["id"].startswith(ident)]
    return hits[0] if len(hits) == 1 else None


def cmd_asleep(args):
    rost = roster.Roster(args.state_dir or state.state_dir())
    rows = [a.asleep for a in roster.load_asleep(rost)]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    now = time.time()
    for r in rows:
        print("\t".join([r["state"], fmt_age(now - (r.get("ended_at") or now)), r["kind"], r.get("title") or "",
                         r.get("tmux_session") or "", r.get("cwd") or "", r["id"]]))
    return 0


def cmd_resume(args):
    tmux = make_tmux(args)
    disc = discovery(args, tmux)
    rost = roster.Roster(disc.state.dir)
    d = rost.read()
    roster.settle(d, procmod.snapshot())
    rec = find_record(d, args.id)
    if not rec:
        print(f"tmux-ai-nav: no recorded session matches {args.id!r}", file=sys.stderr)
        return 1
    client = args.client if args.client and args.client in tmux.clients() else None
    current = tmux.client_format(client, "#{session_id}").strip() if client else None
    return resume_session(tmux, disc, rost, rec, client, current or None, cli=True)


def cmd_hibernate(args):
    tmux, disc, agent = pane_agent(args)
    if not agent:
        return 1
    try:
        title = hibernate.hibernate(disc, roster.Roster(disc.state.dir), agent.pid, agent.session_id)
    except (hibernate.HibernateError, TmuxError) as e:
        tmux.run("display-message", f"tmux-ai-nav: {e}", check=False)
        print(f"tmux-ai-nav: {e}", file=sys.stderr)
        return 1
    tmux.run("display-message", f"hibernated: {title}", check=False)
    return 0


def cmd_forget(args):
    rost = roster.Roster(args.state_dir or state.state_dir())
    with rost.update() as d:
        rec = find_record(d, args.id)
        if rec:
            roster.forget(d, roster.key(rec["kind"], rec["id"]))
    if not rec:
        print(f"tmux-ai-nav: no recorded session matches {args.id!r}", file=sys.stderr)
        return 1
    return 0


def seen_now(disc, extra=(), at=None):
    visible = {p.pane_id for p in disc.tmux.panes() if p.on_screen}
    disc.update_seen(visible, extra=extra, at=at, focus=disc.tmux.client_panes())


def previous_agent(disc, client, current, agents):
    """The agent whose pane `client` looked at before `current`, or None."""
    by_pane = {a.pane_id: a for a in agents if a.pane_id}
    try:
        pane = state.previous_pane(disc.state.read(), disc.server(), client, current, by_pane)
    except Exception:
        return None
    return by_pane.get(pane)


def cmd_last(args):
    """prefix A: back to the agent pane you were on before, across sessions and windows;
    pressing it again bounces between the two."""
    tmux = make_tmux(args)
    disc = discovery(args, tmux)
    client = args.client if args.client in tmux.clients() else None
    current = tmux.client_format(client, "#{session_id}").strip() if client else None
    target = previous_agent(disc, client, args.pane, disc.agents(current_session=current or None, record_seen=False))
    if not target:
        tmux.run("display-message", "tmux-ai-nav: no previous agent pane yet", check=False)
        return 0
    try:
        tmux.jump(client, target.tmux_session_id, target.window_id, target.pane_id)
    except TmuxError as e:
        tmux.run("display-message", f"tmux-ai-nav: can't jump to {target.title}: {e}", check=False)
        return 0
    if client:  # don't wait for the hooks: a quick second press should bounce back
        with disc.state.update() as d:
            state.record_focus(d, disc.server(), {client: args.pane})
            state.record_focus(d, disc.server(), {client: target.pane_id})
    seen_now(disc, extra=[target.pane_id])
    return 0


def cmd_seen(args):
    """Hook target: must stay quiet and never fail loudly (run-shell output lands in panes).

    --delay waits before looking (a detaching client is still listed while its hook runs)
    but records the time the hook fired, so a session finishing during the wait still
    counts as finished after it left the screen.
    """
    try:
        at = time.time()
        if args.delay:
            time.sleep(args.delay)
        seen_now(discovery(args), at=at)
    except Exception:
        pass
    return 0


def pane_agent(args):
    tmux = make_tmux(args)
    disc = discovery(args, tmux)
    agent = next((a for a in disc.agents(record_seen=False) if a.pane_id == args.pane), None)
    if not agent:
        tmux.run("display-message", "tmux-ai-nav: no AI session in this pane", check=False)
    return tmux, disc, agent


def cmd_later(args):
    tmux, disc, agent = pane_agent(args)
    if not agent:
        return 1
    on = disc.toggle_later(agent)
    tmux.run("display-message", f"{'flagged' if on else 'unflagged'} for later: {agent.title}", check=False)
    return 0


def cmd_pin(args):
    tmux, disc, agent = pane_agent(args)
    if not agent:
        return 1
    on = disc.toggle_pin(agent)
    tmux.run("display-message", f"{'pinned' if on else 'unpinned'}: {agent.title}", check=False)
    return 0


def cmd_watch(args):
    """--start (from the plugin): replace this server's watcher with a fresh detached one
    (it runs with notifications off too: it also records sessions for resuming). --stop: stop it."""
    from . import notify

    disc = discovery(args)
    if args.test:
        from .agents import Agent
        sample = Agent(kind="claude", pid=0, session_id="test", name="example", cwd=os.getcwd(), status="idle",
                       since=time.time(), tmux_session="example", window_name="test", title="Test notification")
        notify.deliver(disc.tmux, sample, args.test, notify.options(disc.tmux))
        return 0
    if not (args.start or args.stop):
        return notify.watch(disc)
    server = disc.server()
    notify.stop_existing(disc.state.dir, server)
    if args.stop:
        return 0
    cmd = self_command() + server_flags(args)
    if args.sessions_dir:
        cmd += ["--sessions-dir", args.sessions_dir]
    if args.state_dir:
        cmd += ["--state-dir", args.state_dir]
    subprocess.Popen(cmd + ["watch"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    return 0


def cmd_demo(args):
    from . import demo
    from .ui import pick

    locale.setlocale(locale.LC_ALL, "")
    data = demo.Demo()
    choice, _ = pick(data.agents, here_pane=data.here, toggle_later=data.toggle_later, summarize=data.summary,
                     toggle_pin=data.toggle_pin, scopes=views.opener_scopes(*data.opener), memory=args.memory,
                     asleep=data.asleep, forget=data.forget, hibernate=data.hibernate)
    if choice is not None and choice.asleep:
        print(f"would resume {choice.title} in a new window in {choice.tmux_session}")
    elif choice is not None:
        print(f"would jump to {choice.location} ({choice.title})")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tmux-ai-nav", description=__doc__.split("\n")[0])
    ap.add_argument("-L", dest="socket_name", help="tmux socket name")
    ap.add_argument("-S", dest="socket_path", help="tmux socket path")
    ap.add_argument("--sessions-dir", help="Claude sessions dir (default ~/.claude/sessions)")
    ap.add_argument("--state-dir", help="seen/later state dir (default ~/.local/state/tmux-ai-navigator)")
    ap.add_argument("--extras", help="extras command (default: the @ainav-extras tmux option)")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("list", help="print agents")
    p.add_argument("--json", action="store_true")
    p.add_argument("--all", action="store_true", help="include sessions not running in tmux")
    p.add_argument("--sort", choices=["priority", "session"], default="priority")
    p.add_argument("--memory", action="store_true", help="add each agent's memory, alone and with its child processes")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("seen", help="record panes on screen as seen (for tmux hooks)")
    p.add_argument("--delay", type=float, default=0, help="seconds to wait before looking")
    p.set_defaults(func=cmd_seen)

    p = sub.add_parser("later", help="toggle the later flag on the agent in a pane")
    p.add_argument("--pane", required=True)
    p.set_defaults(func=cmd_later)

    p = sub.add_parser("pin", help="pin or unpin the agent in a pane (top of the picker)")
    p.add_argument("--pane", required=True)
    p.set_defaults(func=cmd_pin)

    p = sub.add_parser("last", help="jump to the agent pane you were on before (for key bindings)")
    p.add_argument("--client", help="#{client_tty} of the client to switch")
    p.add_argument("--pane", required=True, help="#{pane_id} the key was pressed in")
    p.set_defaults(func=cmd_last)

    p = sub.add_parser("open", help="toggle the picker window (for key bindings)")
    p.add_argument("--client", help="#{client_tty} of the client to switch")
    p.add_argument("--pane", required=True, help="#{pane_id} the key was pressed in")
    p.add_argument("--popup", metavar="WxH", help="open in a popup of this size (tmux 3.2+), e.g. 90%%x85%%")
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("ui", help="run the picker in this terminal")
    p.add_argument("--client")
    p.add_argument("--origin", help="window to return to on quit")
    p.add_argument("--here", help="pane the picker was opened from")
    p.add_argument("--session", help="tmux session (id) the picker was opened from")
    p.add_argument("--session-name", help="its name, for the session tab")
    p.add_argument("--cwd", help="folder of the pane it was opened from, for the project tab")
    p.set_defaults(func=cmd_ui)

    p = sub.add_parser("watch", help="notify when agents finish or need you (runs until tmux exits)")
    p.add_argument("--start", action="store_true", help="start a detached watcher, replacing a running one")
    p.add_argument("--stop", action="store_true", help="stop this tmux server's watcher")
    p.add_argument("--test", choices=["done", "waiting"], help="send a sample notification with your settings")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("asleep", help="list sessions that stopped with tmux (or were hibernated), to resume")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_asleep)

    p = sub.add_parser("resume", help="resume a recorded session in a new tmux window")
    p.add_argument("id", help="session id, or enough of its start to be unique")
    p.add_argument("--client", help="#{client_tty} of the client to switch")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("forget", help="drop a session from the asleep list")
    p.add_argument("id", help="session id, or enough of its start to be unique")
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser("hibernate", help="stop the idle agent in a pane, keeping it in the asleep tab")
    p.add_argument("--pane", required=True)
    p.set_defaults(func=cmd_hibernate)

    p = sub.add_parser("demo", help="run the picker on made-up sessions (no tmux needed)")
    p.add_argument("--memory", action="store_true", help="show the memory column, as @ainav-memory does")
    p.set_defaults(func=cmd_demo)

    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        args.cmd = "ui"
        args.client = args.origin = args.here = args.session = args.session_name = args.cwd = None
        args.func = cmd_ui
    try:
        return args.func(args)
    except TmuxError as e:
        print(f"tmux-ai-nav: {e}", file=sys.stderr)
        return 1
