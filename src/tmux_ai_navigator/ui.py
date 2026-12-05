"""curses picker: sectioned agent list with a preview; type to search, Enter to jump."""
import curses
import os
import re
import textwrap
import time
import unicodedata
import zlib

from . import markdown, transcript, views
from .agents import arrange, fmt_age, fmt_bytes
from .views import OLDER

MODES = list(views.MODES)
ITALIC = getattr(curses, "A_ITALIC", 0)
KIND_MARKS = {"codex": "cx", "grok": "gk"}  # shown on rows of agents other than Claude Code
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
TICK_MS = 250
REFRESH_S = 1.0
BADGE_COLORS = {"warn": "err", "info": "accent", "dim": "dim"}
MEMORY_HIGH = 2 * 2 ** 30  # an agent's memory is shown in orange from here

HELP = "enter jump · type to search · ↑↓ move · ⇥ tabs · ^s group · ^l later · ^t pin · ^x hibernate · esc clear/quit"
ASLEEP_HELP = "enter resume · ^x forget · type to search · ↑↓ move · ⇥ tabs · esc clear/quit"
ASLEEP_SCOPE = {"kind": "asleep", "value": "", "label": "asleep"}
ASLEEP_TITLES = {"resuming": "RESUMING", "stopped": "TMUX STOPPED", "hibernated": "HIBERNATED"}
RESUMING_S = 60    # a resumed session not seen running after this is offered again (roster.RESUME_GUARD_S)
CONFIRM_S = 3.0    # the second ^x has to come this soon

# Tokyo Night (night), as the nearest xterm-256 colors; -1/None = terminal default
TOKYO_NIGHT = {
    "text": 153,     # fg       #c0caf5
    "name": 153,     # window names, bold
    "muted": 146,    # fg_dark  #a9b1d6
    "dim": 67,       # dark5    #737aa2
    "line": 60,      # comment  #565f89
    "head": 111,     # blue     #7aa2f7
    "accent": 111,
    "wait": 215,     # orange   #ff9e64
    "later": 179,    # yellow   #e0af68
    "busy": 117,     # cyan     #7dcfff
    "done": 149,     # green    #9ece6a
    "prompt": 141,   # purple   #bb9af7
    "err": 210,      # red      #f7768e
    "you": 111,
    "claude": 141,
    "sel_bg": 236,   # bg_highlight #292e42
    "tags": (111, 141, 80, 179, 215, 149, 117, 210),
}
ANSI = {
    "text": None, "name": None, "muted": None, "dim": curses.COLOR_WHITE, "line": curses.COLOR_WHITE,
    "head": curses.COLOR_CYAN, "accent": curses.COLOR_CYAN, "wait": curses.COLOR_YELLOW,
    "later": curses.COLOR_YELLOW, "busy": curses.COLOR_CYAN, "done": curses.COLOR_GREEN,
    "prompt": curses.COLOR_GREEN, "err": curses.COLOR_RED, "you": curses.COLOR_BLUE,
    "claude": curses.COLOR_MAGENTA, "sel_bg": -1,
    "tags": (curses.COLOR_CYAN, curses.COLOR_MAGENTA, curses.COLOR_YELLOW, curses.COLOR_GREEN,
             curses.COLOR_BLUE, curses.COLOR_RED),
}


# ---- text helpers -------------------------------------------------------------------------

def cell_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def width(s):
    return sum(cell_width(c) for c in s)


def fit(s, w, pad=False):
    """Cut s to w display columns (with "…" when cut); optionally pad to exactly w."""
    if w <= 0:
        return ""
    if width(s) > w:
        out, n = [], 0
        for c in s:
            cw = cell_width(c)
            if n + cw > w - 1:
                break
            out.append(c)
            n += cw
        s = "".join(out) + "…"
    return s + " " * (w - width(s)) if pad else s


def clean(s):
    return "".join(c if c.isprintable() else " " for c in (s or ""))


def plain(md):
    """Light markdown cleanup for the preview: drop emphasis/code markers and blank runs."""
    md = re.sub(r"```.*?```", "[code]", md or "", flags=re.S)
    md = re.sub(r"\*\*|__|`", "", md)
    md = re.sub(r"^#+\s*", "", md, flags=re.M)
    md = re.sub(r"\n\s*\n+", "\n", md)
    return "\n".join(clean(l) for l in md.split("\n"))


def wrap(text, w, limit):
    """Wrap to at most `limit` lines of width w, marking the cut with "…"."""
    out = []
    for para in text.split("\n"):
        out += textwrap.wrap(para, max(10, w), break_long_words=True, replace_whitespace=False) or [""]
        if len(out) > limit:
            break
    if len(out) > limit:
        out = out[:limit]
        out[-1] = fit(out[-1] + " …", w)
    return out


# ---- model ---------------------------------------------------------------------------------

def search_terms(query):
    """(terms, case sensitive?): all words must match; a capital makes it case sensitive."""
    return query.split(), any(c.isupper() for c in query)


def matches(agent, query, extra=""):
    """extra: more text to search, e.g. the preview's last prompt and reply."""
    terms, smart = search_terms(query)
    if not terms:
        return True
    hay = agent.search_text() + (" " + extra if extra else "")
    if not smart:
        hay, terms = hay.lower(), [t.lower() for t in terms]
    return all(t in hay for t in terms)


def agent_key(a):
    return (a.pid, a.session_id)


def fit_left(s, w):
    """Like fit, but keeps the end: "…/code/api"."""
    if width(s) <= w:
        return s
    out, n = [], 0
    for c in reversed(s):
        if n + cell_width(c) > w - 1:
            break
        out.append(c)
        n += cell_width(c)
    return "…" + "".join(reversed(out))


_SETUP = re.compile(r"^(?:cd\s+\S+|[A-Za-z_][A-Za-z0-9_]*=\S*)\s*(?:&&|;)\s*")
_SETUP_LINE = re.compile(r"^(?:cd\s+\S+|[A-Za-z_][A-Za-z0-9_]*=\S*)\s*$")


def short_command(cmd):
    """The interesting part of a shell command: past `cd dir &&` and `VAR=...` setup lines."""
    for line in (cmd or "").splitlines():
        line = line.strip()
        while _SETUP.match(line):
            line = _SETUP.sub("", line, count=1)
        if line and not _SETUP_LINE.match(line):
            return clean(line)
    return clean((cmd or "").strip().splitlines()[0]) if (cmd or "").strip() else ""


def build_items(agents, query, scope, mode, show_older, now=None, text=None):
    """Display items: ("header", key, title, n) | ("agent", agent) | ("more", n).

    The OLDER section folds into one "more" row unless expanded or searching. text(agent):
    more searchable text (the preview), only fetched while searching.
    """
    shown = [a for a in agents if views.in_scope(a, scope)
             and matches(a, query, text(a) if text and query.strip() else "")]
    items = []
    for key, title, group in arrange(shown, mode, now):
        items.append(("header", key, title, len(group)))
        if key == "older" and not (show_older or query):
            items.append(("more", len(group)))
        else:
            items += [("agent", a) for a in group]
    return items, shown


def build_asleep(sleeping, query, now=None, text=None):
    """Display items for the asleep tab: sessions being resumed, then those stopped with tmux,
    then hibernated ones, newest first."""
    now = now or time.time()
    shown = [a for a in sleeping if matches(a, query, text(a) if text and query.strip() else "")]
    groups = {k: [] for k in ASLEEP_TITLES}
    for a in shown:
        groups[asleep_group(a, now)].append(a)
    items = []
    for k, title in ASLEEP_TITLES.items():
        if groups[k]:
            items.append(("header", k, title, len(groups[k])))
            items += [("agent", a) for a in sorted(groups[k], key=lambda a: -(a.since or 0))]
    return items, shown


def forget_note(a):
    size = (a.asleep or {}).get("stash_size")
    if size:
        return f"its backup ({fmt_bytes(size)}) is deleted too"
    return "only this list forgets it; the conversation stays on disk"


def asleep_group(a, now):
    r = a.asleep or {}
    at = r.get("resuming_at")
    if isinstance(at, (int, float)) and 0 <= now - at < RESUMING_S:
        return "resuming"
    return "hibernated" if r.get("state") == "hibernated" else "stopped"


def item_key(it):
    return agent_key(it[1]) if it[0] == "agent" else OLDER if it[0] == "more" else None


class Tab:
    """One scope, with its own search, cursor and OLDER folding while the picker is open."""

    def __init__(self, scope, back=False, query="", show_older=False, sel_key=None):
        self.scope, self.back = scope, back
        self.query, self.show_older, self.sel_key, self.top = query, show_older, sel_key, 0

    def label(self, w=22):
        if not self.back:
            s = self.scope
            return fit_left(s["label"], w) if s["kind"] == "project" else fit(s["label"], w)
        # name only what it restores: "↺ back · web · "auth"", "↺ back · older"
        parts = []
        if self.scope["kind"] == "project":
            parts.append(fit_left(self.scope["label"], 16))
        elif self.scope["kind"] == "session":
            parts.append(fit(self.scope["label"], 16))
        if self.query:
            parts.append(f'"{fit(self.query, 12)}"')
        elif self.show_older and not parts:
            parts.append("older")
        return " · ".join(["↺ back"] + parts)


def tab_property(name):
    return property(lambda self: getattr(self.tab, name), lambda self, v: setattr(self.tab, name, v))


class Picker:
    query = tab_property("query")
    sel_key = tab_property("sel_key")
    top = tab_property("top")
    show_older = tab_property("show_older")

    def __init__(self, load, here_pane=None, toggle_later=None, summarize=None, warning=None,
                 scopes=None, back=None, default_tab="all", previous=None, toggle_pin=None, memory=False,
                 asleep=None, forget=None, resumable=None, hibernate=None):
        self.load = load                # () -> list[Agent]
        self.asleep_cb = asleep         # () -> list[Agent] of sessions that aren't running (roster.py)
        self.forget_cb = forget         # agent -> forgets an asleep session
        self.hibernate_cb = hibernate   # agent -> stops it, keeping it asleep; returns a message
        self.resumable = resumable or (lambda rec: "")  # record -> why it can't be resumed, or ""
        self.sleeping = []
        self.confirm = None             # (action, row key, time) waiting for the second ^x
        self.memory = memory            # a memory column (@ainav-memory)
        self.toggle_later_cb = toggle_later
        self.toggle_pin_cb = toggle_pin
        self.summarize = summarize or transcript.summary  # session id -> {"user", "assistant"}
        self.warning = warning          # () -> problem to show in the footer, or ""
        self.here = here_pane
        self.agents = []
        self.shown = []
        self.mode_idx = 0
        self.tabs = [Tab(s) for s in (scopes or [dict(views.ALL)])]
        if asleep:
            self.tabs.append(Tab(dict(ASLEEP_SCOPE)))
        kinds = [t.scope["kind"] for t in self.tabs]
        self.tab_idx = kinds.index(default_tab) if default_tab in kinds else 0
        if back:  # a recent view to come back to: first tab, and where we open
            self.tabs.insert(0, Tab(back["scope"], True, back["query"], back["show_older"], back["next"]))
            self.mode_idx = MODES.index(back["mode"])
            self.tab_idx = 0
        self.view = None                # what to save as the back view after a jump
        self.previous_cb = previous     # agents -> pane of the agent you were on before, marked ↩
        self.previous = None
        self.error = ""
        self.flash = ""

    @property
    def tab(self):
        return self.tabs[self.tab_idx]

    @property
    def in_asleep(self):
        return self.tab.scope["kind"] == "asleep"

    def preview_text(self, a):
        """The preview's prompt and reply, so search finds what the right pane shows."""
        try:
            s = self.summarize(a.session_id) or {}
        except Exception:
            return ""
        return f"{s.get('user', '')} {s.get('assistant', '')}"

    def refresh(self):
        try:
            self.agents = self.load()
            if self.asleep_cb:
                live = {a.session_id for a in self.agents}
                self.sleeping = [a for a in self.asleep_cb() if a.session_id not in live]
                for t in self.tabs:
                    if t.scope["kind"] == "asleep":
                        t.scope["label"] = f"asleep {len(self.sleeping)}" if self.sleeping else "asleep"
            if self.previous_cb and self.previous is None:
                self.previous = self.previous_cb(self.agents) or ""
            self.error = (self.warning() if self.warning else "") or ""
        except Exception as e:  # keep the UI alive; show the problem in the status line
            self.error = f"refresh failed: {e}"

    # ---- drawing ------------------------------------------------------------------------

    def colors(self):
        """Tokyo Night on 256-color terminals (nearest xterm-256 entries, since tmux 3.0a won't
        pass truecolor through curses); plain ANSI colors and reverse video otherwise."""
        curses.use_default_colors()
        rich = curses.COLORS >= 256
        pal = TOKYO_NIGHT if rich else ANSI
        n = 0

        def pair(fg, bg=-1):
            nonlocal n
            if fg is None and bg == -1:
                return 0
            n += 1
            curses.init_pair(n, -1 if fg is None else fg, bg)
            return curses.color_pair(n)

        sel_bg = pal["sel_bg"]
        self.c, self.cs = {}, {}  # normal, and on the selected row
        for k, fg in pal.items():
            if k in ("sel_bg", "tags"):
                continue
            self.c[k] = pair(fg)
            self.cs[k] = pair(fg, sel_bg) if rich else self.c[k] | curses.A_REVERSE
        self.tag_colors = [pair(fg) for fg in pal["tags"]]
        self.tag_colors_sel = ([pair(fg, sel_bg) for fg in pal["tags"]] if rich
                               else [t | curses.A_REVERSE for t in self.tag_colors])

    def tag_attr(self, tag, chosen=False):
        colors = self.tag_colors_sel if chosen else self.tag_colors
        return colors[zlib.crc32(tag.encode()) % len(colors)]

    def icon(self, a, c=None):
        c = c or self.c
        if a.asleep:
            if asleep_group(a, time.time()) == "resuming":
                return SPINNER[int(time.time() * 4) % len(SPINNER)], c["busy"]
            return "z", c["dim"]
        if a.status == "waiting":
            return "◉", c["wait"] | curses.A_BOLD
        if a.done:
            return "✓", c["done"] | curses.A_BOLD
        if a.status == "busy":
            return SPINNER[int(time.time() * 4) % len(SPINNER)], c["busy"] | curses.A_BOLD
        if a.later:
            return "⚑", c["later"]
        return "○", c["dim"]  # idle, or "shell": idle with a background shell (the $ on the right)

    def put(self, y, x, text, attr=0):
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass

    def draw_row(self, y, x0, w, it, chosen, now, win_w=0):
        c = self.cs if chosen else self.c
        self.put(y, x0, " " * w, c["text"])
        if chosen:
            self.put(y, x0, "▌", c["accent"])
        elif it[0] == "agent" and it[1].pane_id and it[1].pane_id == self.here:
            self.put(y, x0, "▸", c["accent"] | curses.A_BOLD)  # where the picker was opened from
        elif it[0] == "agent" and it[1].pane_id and it[1].pane_id == self.previous:
            self.put(y, x0, "↩", c["muted"])  # where prefix A goes
        if it[0] == "more":
            self.put(y, x0 + 3, fit(f"▸ {it[1]} older than a day · enter to show", w - 4), c["dim"])
            return
        a = it[1]
        ch, attr = self.icon(a, c)
        self.put(y, x0 + 1, ch, attr)
        age = fmt_age(a.age(now))
        tag = fit(a.tag, 10)
        badge = fit(clean(a.badge), 8)
        mark = KIND_MARKS.get(a.kind, "")
        loop = "↻" if a.loops else ""
        shells = ("$" + (str(len(a.shells)) if len(a.shells) > 1 else "")) if a.shells else ""
        right_w = width(tag) + 1 + 5 + (width(badge) + 1 if badge else 0) + (len(mark) + 1 if mark else 0) \
            + (2 if loop else 0) + (len(shells) + 1 if shells else 0) + (5 if self.memory else 0)
        title = clean(a.title)
        bold = curses.A_BOLD if a.section(now) in ("needs", "working") else 0
        x = x0 + 3
        room = w - 4 - right_w - 2
        if win_w:
            # tmux window name first: it's how windows are named and found day to day
            self.put(y, x, fit(clean(a.window_label), win_w), c["name"] | curses.A_BOLD)
            x += win_w + 2
            room -= win_w + 2
        same = a.window_label and a.window_label.lower() == a.title.lower()
        title_attr = (c["text"] | bold) if not win_w else c["text"] if bold else c["muted"]
        self.put(y, x, fit("" if same else title, room), title_attr)
        x = x0 + w - right_w - 1
        if shells:
            self.put(y, x, shells, c["busy"])
            x += len(shells) + 1
        if loop:
            self.put(y, x, loop, c["busy"] | curses.A_BOLD)
            x += 2
        if mark:
            self.put(y, x, mark, c["muted"])
            x += len(mark) + 1
        if badge:
            self.put(y, x, badge, c[BADGE_COLORS.get(a.badge_style, "dim")])
            x += width(badge) + 1
        self.put(y, x, tag, self.tag_attr(a.tag, chosen))
        x += width(tag) + 1
        if self.memory:
            rss = a.memory["rss"] if a.memory else None
            self.put(y, x, fmt_bytes(rss).rjust(4), c["wait"] if rss and rss >= MEMORY_HIGH else c["dim"])
            x += 5
        self.put(y, x, age.rjust(5), c["dim"])

    def draw_tabs(self, x, room):
        """Tab bar from x within room columns; scrolls so the active tab stays visible."""
        labels = [f" {fit(t.label(), max(4, room - 6))} " for t in self.tabs]
        widths = [width(l) for l in labels]
        first = 0
        while first < self.tab_idx and sum(widths[first:self.tab_idx + 1]) + (self.tab_idx - first) + 2 > room:
            first += 1
        end = x + room
        if first:
            self.put(0, x, "‹", self.c["dim"])
            x += 2
        for i in range(first, len(self.tabs)):
            if x + widths[i] > end - (2 if i < len(self.tabs) - 1 else 0):
                self.put(0, min(x, end - 1), "›", self.c["dim"])
                break
            if i == self.tab_idx:
                attr = self.cs["accent"] | curses.A_BOLD
            else:
                attr = self.c["prompt"] if self.tabs[i].back else self.c["dim"]
            self.put(0, x, labels[i], attr)
            x += widths[i] + 1

    def draw_header(self, w, counts):
        self.put(0, 1, "agents", self.c["head"] | curses.A_BOLD)
        right = MODES[self.mode_idx]
        self.draw_tabs(9, w - 9 - width(right) - 3)
        self.put(0, w - width(right) - 1, right, self.c["dim"])
        parts = []
        for key, label, attr in (("needs", "need you", self.c["wait"] | curses.A_BOLD),
                                 ("working", "working", self.c["busy"]),
                                 ("today", "today", self.c["text"]), ("older", "older", self.c["dim"])):
            if counts.get(key):
                parts.append((f"{counts[key]} {label}", attr))
        if self.sleeping and not self.in_asleep:
            parts.append((f"{len(self.sleeping)} asleep", self.c["dim"]))
        total = sum(width(p) for p, _ in parts) + 3 * max(0, len(parts) - 1)
        x = w - total - 1
        if x > 3 + width(self.query) + 4:  # counts on the search line, when they fit
            for p, attr in parts:
                self.put(1, x, p, attr)
                x += width(p) + 3

    def draw_preview(self, a, x, y, w, h, now):
        if not a or w < 20 or h < 3:
            return
        lines = []  # (text, attr)
        for t in wrap(clean(a.title), w, 2):
            lines.append((t, self.c["text"] | curses.A_BOLD))
        home = os.path.expanduser("~")
        cwd = "~" + a.cwd[len(home):] if a.cwd.startswith(home) else a.cwd
        lines.append((cwd + (f" · {a.branch}" if a.branch else ""), self.c["dim"]))
        if a.asleep:
            self.asleep_lines(a, lines, now)
            loc = None
        else:
            loc = f"{a.location} {clean(a.window_name or '')}  ·  {a.pane_id or '-'}"
        if loc is None:
            pass
        elif a.other_sessions:
            loc += f"  ·  also in {', '.join(a.other_sessions)}"
        if loc is None:
            pass
        elif a.pane_id and a.pane_id == self.here:
            loc += "  ·  ▸ you're here"
        elif a.pane_id and a.pane_id == self.previous:
            loc += "  ·  ↩ prefix A goes here"
        if loc is not None:
            lines.append((loc, self.c["dim"]))
        age = fmt_age(a.age(now))
        if a.asleep:
            st = None
        elif a.status == "waiting":
            st, attr = f"◉ waiting for you · {age}", self.c["wait"] | curses.A_BOLD
        elif a.done:
            st, attr = f"✓ finished {age} ago", self.c["done"] | curses.A_BOLD
        elif a.status == "busy":
            st, attr = f"working · {age}", self.c["busy"]
        else:
            st, attr = f"idle · {age}", self.c["dim"]
        if st is not None:
            if a.later:
                st += "  ⚑ later"
            if a.pinned:
                st += "  pinned"
            lines.append((st, attr))
        if self.memory and a.memory:
            m = a.memory
            text = f"memory {fmt_bytes(m['rss'])}"
            if m["children"]:
                n = m["children"]
                text += f" · {fmt_bytes(m['tree'])} with {n} child process{'es' if n > 1 else ''}"
            lines.append((text, self.c["wait"] if m["rss"] >= MEMORY_HIGH else self.c["dim"]))
        for lp in a.loops[:3]:
            when = f" · next {time.strftime('%-I:%M%p', time.localtime(lp['next'])).lower()}" \
                if lp.get("next") and lp["kind"] == "wakeup" else ""
            sched = lp['schedule'][:1].lower() + lp['schedule'][1:]
            text = f"↻ {sched}{when}" + (f" · {clean(lp['prompt'])}" if lp.get("prompt") else "")
            lines += [(t, self.c["busy"]) for t in wrap(text, w, 2)][:2]
        for sh in a.shells[:3]:
            started = f" · {fmt_age(now - sh['started'])}" if sh.get("started") else ""
            lines += [(t, self.c["busy"]) for t in wrap(f"$ {short_command(sh['command']) or 'background shell'}{started}",
                                                          w, 1)]
        if len(a.shells) > 3:
            lines.append((f"$ +{len(a.shells) - 3} more", self.c["busy"]))
        if a.extra_lines:
            lines.append(("", 0))
            for n in a.extra_lines:
                lines += [(t, self.c["muted"]) for t in wrap(clean(n), w, 2)]
        s = self.summarize(a.session_id)
        if s.get("user"):
            lines.append(("", 0))
            lines.append(("you ›", self.c["you"] | curses.A_BOLD))
            lines += [("  " + t, self.c["text"]) for t in wrap(plain(s["user"]), w - 2, 3)]
        if s.get("assistant"):
            lines.append(("", 0))
            lines.append((f"{a.kind} ›", self.c["claude"] | curses.A_BOLD))
            room = max(1, h - len(lines))
            md = markdown.render(s["assistant"], w - 2)
            if len(md) > room:
                md = md[:room - 1] + [[("…", "dim")]]
            lines += [[("  ", 0)] + [(t, self.md_attr(st)) for t, st in line] for line in md]
        terms = search_terms(self.query)
        for i, line in enumerate(lines[:h]):
            segs = line if isinstance(line, list) else [line]
            self.put_segments(y + i, x, w, self.highlight(segs, *terms))

    def asleep_lines(self, a, lines, now):
        """Preview lines for a session that isn't running: where it was, what happened, whether
        it can come back."""
        r = a.asleep
        where = " ".join(x for x in (r.get("tmux_session") or "", clean(r.get("window_name") or "")) if x)
        lines.append((f"was in {where}" if where else "wasn't in a named tmux session", self.c["dim"]))
        ago = fmt_age(a.age(now))
        group = asleep_group(a, now)
        if group == "resuming":
            lines.append((f"resuming · started {fmt_age(now - r['resuming_at'])} ago", self.c["busy"]))
        elif group == "hibernated":
            size = r.get("stash_size")
            lines.append((f"z hibernated {ago} ago" + (f" · backup {fmt_bytes(size)}" if size else ""),
                          self.c["dim"]))
        else:
            lines.append((f"z tmux stopped while it was running · {ago} ago", self.c["dim"]))
        why = self.resumable(r)
        if why:
            lines.append((f"can't resume: {why}", self.c["err"]))
        else:
            lines.append(("enter: resume it in a new window · ^x: forget it", self.c["muted"]))

    def md_attr(self, style):
        c = self.c
        return {"text": c["muted"], "bold": c["text"] | curses.A_BOLD, "em": c["muted"] | ITALIC,
                "code": c["busy"], "head": c["head"] | curses.A_BOLD, "quote": c["muted"] | ITALIC,
                "dim": c["dim"], "border": c["line"], "codeblock": c["muted"]}.get(style, c["muted"])

    @staticmethod
    def highlight(segs, terms, smart):
        """Split segments so search matches can be drawn reversed."""
        if not terms:
            return segs
        pat = re.compile("|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)),
                         0 if smart else re.I)
        out = []
        for text, attr in segs:
            pos = 0
            for m in pat.finditer(text):
                if m.start() > pos:
                    out.append((text[pos:m.start()], attr))
                out.append((m.group(), attr | curses.A_REVERSE))
                pos = m.end()
            if pos < len(text):
                out.append((text[pos:], attr))
        return out

    def put_segments(self, y, x, w, segs):
        used = 0
        for text, attr in segs:
            if used >= w:
                break
            part = fit(text, w - used) if width(text) > w - used else text
            self.put(y, x + used, part, attr)
            used += width(part)

    def draw(self, items, sel, now):
        scr = self.scr
        h, w = scr.getmaxyx()
        scr.erase()
        counts = {}
        for a in ([] if self.in_asleep else self.shown):
            k = a.section(now)
            counts[k] = counts.get(k, 0) + 1
        self.draw_header(w, counts)

        side = w >= 110
        list_w = max(60, min(100, w * 11 // 20)) if side else w
        bottom_h = 0 if side or h < 20 else min(12, h // 3)
        top, list_h = 3, max(1, h - 4 - bottom_h)

        # keep the selection on screen, with its section header when there's room
        if sel is not None:
            if sel < self.top:
                self.top = sel - 1 if sel > 0 and items[sel - 1][0] == "header" else sel
            elif sel >= self.top + list_h:
                self.top = sel - list_h + 1
        self.top = max(0, min(self.top, max(0, len(items) - list_h)))

        labels = [width(clean(it[1].window_label)) for it in items if it[0] == "agent"]
        win_w = min(24, max(labels)) if labels and max(labels) else 0
        for i, it in enumerate(items[self.top:self.top + list_h]):
            y = top + i
            if it[0] == "header":
                attr = {"needs": self.c["wait"], "working": self.c["busy"], "pinned": self.c["accent"]}.get(it[1], self.c["head"])
                if it[1].startswith("p:"):
                    attr = self.tag_attr(it[1][2:])
                self.put(y, 1, it[2], attr | curses.A_BOLD)
                self.put(y, 2 + width(it[2]), str(it[3]), self.c["dim"])
            else:
                self.draw_row(y, 0, list_w, it, self.top + i == sel, now, win_w)
        if not items:
            if self.in_asleep and not self.query:
                msg = "nothing asleep · sessions running when tmux stops show up here, ready to resume"
            elif self.query:
                msg = "no agents match"
            elif self.agents and self.tab.scope["kind"] != "all":
                msg = f"nothing in {self.tab.label(40)} · ⇥ for other tabs"
            else:
                msg = "no AI sessions found in tmux"
            self.put(top, 3, msg, self.c["dim"])

        chosen = items[sel][1] if sel is not None and items[sel][0] == "agent" else None
        if side:
            for y in range(2, h - 1):
                self.put(y, list_w + 1, "│", self.c["line"])
            self.draw_preview(chosen, list_w + 3, top, w - list_w - 4, h - top - 1, now)
        elif bottom_h:
            y0 = h - 1 - bottom_h
            self.put(y0, 0, "─" * (w - 1), self.c["line"])
            self.draw_preview(chosen, 1, y0 + 1, w - 2, bottom_h - 1, now)

        foot = self.error or self.flash or (ASLEEP_HELP if self.in_asleep else HELP)
        self.put(h - 1, 1, fit(foot, w - 2), self.c["err"] if self.error else self.c["dim"])
        self.put(1, 1, "›", self.c["prompt"] | curses.A_BOLD)
        if self.query:
            self.put(1, 3, fit(self.query, w - 4), self.c["text"])
        else:
            self.put(1, 3, "type to search", self.c["dim"])
        try:
            scr.move(1, min(w - 1, 3 + width(self.query)))
        except curses.error:
            pass
        scr.refresh()
        return list_h

    # ---- loop ---------------------------------------------------------------------------

    def run(self, scr):
        self.scr = scr
        self.colors()
        # raw, not cbreak: with flow control (IXON) on, ctrl-s would pause output instead of
        # reaching us; ctrl-c arrives as "\x03" and is handled below
        curses.raw()
        curses.curs_set(1)
        scr.keypad(True)
        scr.timeout(TICK_MS)
        self.refresh()
        last = time.time()
        while True:
            now = time.time()
            if self.in_asleep:
                items, self.shown = build_asleep(self.sleeping, self.query, now, self.preview_text)
            else:
                items, self.shown = build_items(self.agents, self.query, self.tab.scope,
                                                MODES[self.mode_idx], self.show_older, now, self.preview_text)
            selectable = [i for i, it in enumerate(items) if it[0] != "header"]
            keys = [item_key(items[i]) for i in selectable]
            if self.sel_key not in keys:
                self.sel_key = keys[0] if keys else None
            sel = selectable[keys.index(self.sel_key)] if self.sel_key is not None else None
            list_h = self.draw(items, sel, now)
            try:
                k = scr.get_wch()
            except curses.error:  # tick: redraw (spinner), refresh data once a second
                k = None
            except KeyboardInterrupt:
                return None
            if time.time() - last >= REFRESH_S:
                self.refresh()
                last = time.time()
            if k is None:
                continue
            self.flash = ""
            confirm, self.confirm = self.confirm, None  # any other key cancels a pending ^x
            pos = keys.index(self.sel_key) if self.sel_key in keys else 0
            move, reset = 0, False
            if k == "\x1b":
                if not self.query:
                    return None
                self.query, reset = "", True
            elif k in ("\x03", "\x07"):
                return None
            elif k in ("\n", "\r", curses.KEY_ENTER):
                if sel is None:
                    continue
                if items[sel][0] == "more":
                    self.show_older = True
                    continue
                if items[sel][1].asleep:
                    why = self.resumable(items[sel][1].asleep)
                    if why:
                        self.flash = f"can't resume: {why}"
                        continue
                    return items[sel][1]
                self.view = views.snapshot(self.tab.scope, self.query, MODES[self.mode_idx],
                                           self.show_older, views.next_key(keys, self.sel_key))
                return items[sel][1]
            elif k in (curses.KEY_UP, "\x10"):
                move = -1
            elif k in (curses.KEY_DOWN, "\x0e"):
                move = 1
            elif k == curses.KEY_PPAGE:
                move = -list_h
            elif k == curses.KEY_NPAGE:
                move = list_h
            elif k == curses.KEY_HOME:
                move = -len(keys)
            elif k == curses.KEY_END:
                move = len(keys)
            elif k == "\t":
                self.tab_idx = (self.tab_idx + 1) % len(self.tabs)
            elif k == curses.KEY_BTAB:
                self.tab_idx = (self.tab_idx - 1) % len(self.tabs)
            elif k == "\x13":
                self.mode_idx, reset = (self.mode_idx + 1) % len(MODES), True
            elif k == "\x0c":
                if sel is not None and items[sel][0] == "agent" and self.toggle_later_cb and not items[sel][1].asleep:
                    a = items[sel][1]
                    on = self.toggle_later_cb(a)
                    self.flash = f"{'flagged' if on else 'unflagged'} for later: {a.title}"
                    self.refresh()
                    last = time.time()
            elif k == "\x14":
                if sel is not None and items[sel][0] == "agent" and self.toggle_pin_cb and not items[sel][1].asleep:
                    a = items[sel][1]
                    on = self.toggle_pin_cb(a)
                    self.flash = f"{'pinned' if on else 'unpinned'}: {a.title}"
                    self.refresh()
                    last = time.time()
            elif k == "\x18":
                if sel is not None and items[sel][0] == "agent":
                    a = items[sel][1]
                    row = item_key(items[sel])
                    action = "forget" if a.asleep else "hibernate"
                    cb = self.forget_cb if a.asleep else self.hibernate_cb
                    if not cb:
                        pass
                    elif confirm and confirm[:2] == (action, row) and time.time() - confirm[2] < CONFIRM_S:
                        if a.asleep:
                            cb(a)
                            self.flash = f"forgot: {a.title}"
                        else:
                            self.flash = f"hibernating {a.title}…"
                            self.draw(items, sel, time.time())
                            self.flash = cb(a) or ""
                        self.refresh()
                        last = time.time()
                    else:
                        self.confirm = (action, row, time.time())
                        self.flash = (f"^x again to forget {a.title}: {forget_note(a)}" if a.asleep else
                                      f"^x again to hibernate {a.title}: stop it now, resume it later from the asleep tab")
            elif k in (curses.KEY_BACKSPACE, "\x7f", "\x08"):
                self.query, reset = self.query[:-1], True
            elif k == "\x15":
                self.query, reset = "", True
            elif k == "\x17":
                q = self.query.rstrip()
                self.query, reset = q[:len(q) - len(q.split(" ")[-1])], True
            elif isinstance(k, str) and k.isprintable():
                self.query, reset = self.query + k, True
            if move and keys:
                self.sel_key = keys[max(0, min(len(keys) - 1, pos + move))]
            elif reset:
                self.sel_key, self.top = None, 0


def has_terminfo(term):
    dirs = [os.environ.get("TERMINFO"), os.path.expanduser("~/.terminfo"), "/etc/terminfo",
            "/lib/terminfo", "/usr/share/terminfo", "/usr/lib/terminfo"]
    dirs += (os.environ.get("TERMINFO_DIRS") or "").split(":")
    return any(d and (os.path.exists(os.path.join(d, term[0], term))
                      or os.path.exists(os.path.join(d, "%02x" % ord(term[0]), term)))
               for d in dirs)


def upgrade_term():
    """Inside tmux, a plain "screen"/"tmux" TERM limits curses to 8 colors. tmux itself
    understands 256 colors and maps them down for clients that can't show them."""
    term = os.environ.get("TERM", "")
    if os.environ.get("TMUX") and term in ("screen", "tmux") and has_terminfo(term + "-256color"):
        os.environ["TERM"] = term + "-256color"


def pick(load, here_pane=None, toggle_later=None, summarize=None, warning=None, **tabs):
    """Run the picker; returns (agent or None, view to save as the back view or None).
    The agent may be an asleep one (agent.asleep set): the caller resumes it.
    tabs: scopes, back, default_tab, previous, toggle_pin, memory, asleep, forget, resumable
    (see Picker)."""
    os.environ.setdefault("ESCDELAY", "25")
    upgrade_term()
    picker = Picker(load, here_pane, toggle_later, summarize, warning, **tabs)
    choice = curses.wrapper(picker.run)
    return choice, (picker.view if choice is not None else None)
