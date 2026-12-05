"""Copies of hibernated sessions' conversation files, so the agents' own cleanup can't take
them (Claude deletes transcripts after `cleanupPeriodDays`, grok idle sessions after
`storage.cleanup_ttl_days`; Codex rollouts get archived or deleted by hand).

~/.local/share/tmux-ai-navigator/stash/<kind>/<session id>/g-<time ns>/
  manifest.json   {kind, id, stashed_at, items: [{name, src, dir, size}]}
  <name>...       the copies

What gets copied: Claude's transcript and the folder next to it with the same name
(subagent transcripts, tool results), Codex's rollout file, grok's session folder. Only paths
inside the agent's own data folder, and symlinks are copied as links, never followed.

Each copy is a new generation (g-<time>/, its manifest written last); older generations are
removed only once the new one is complete, so there's always a complete copy. Restoring puts
back only what's missing, file by file; a file that exists is left alone (the agent's copy is
the one it was using) and reported if it's smaller than the backup.
"""
import json
import os
import shutil
import stat
import time

from . import claude, codex, grok


class StashError(Exception):
    pass


def base_dir():
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(data, "tmux-ai-navigator", "stash")


def roots(kind):
    """Where each agent keeps conversations: stashing anything else is refused."""
    if kind == "claude":
        return [os.path.join(claude.config_dir(), "projects")]
    if kind == "codex":
        return [os.path.join(codex.home(), "sessions"), os.path.join(codex.home(), "archived_sessions")]
    if kind == "grok":
        return [os.path.join(grok.home(), "sessions")]
    return []


def inside(path, kind):
    real = os.path.realpath(path)
    return any(real.startswith(os.path.realpath(r) + os.sep) for r in roots(kind))


def sources(rec):
    """The paths to copy for a record: [path]."""
    main = rec.get("files")
    if not main:
        raise StashError("no conversation file is known for it")
    if not os.path.exists(main):
        raise StashError(f"its conversation file is gone: {main}")
    if os.path.islink(main) or not inside(main, rec["kind"]):
        raise StashError(f"won't copy {main}: it isn't in {rec['kind']}'s own folder")
    out = [main]
    if rec["kind"] == "claude":
        side = main[:-len(".jsonl")] if main.endswith(".jsonl") else ""
        if side and os.path.isdir(side) and not os.path.islink(side):
            out.append(side)
    return out


def path(kind, session_id, base=None):
    if not session_id or "/" in session_id or session_id in (".", ".."):
        raise StashError(f"odd session id: {session_id!r}")
    return os.path.join(base or base_dir(), kind, session_id)


def tree_size(p):
    if os.path.isfile(p) or os.path.islink(p):
        return os.lstat(p).st_size
    total = 0
    for d, _, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(d, f)).st_size
            except OSError:
                pass
    return total


def rmtree(p):
    """Remove a copy, including read-only folders in it (copies keep the originals' modes):
    folders inside it are made writable first (links aren't followed), then it's removed."""
    if not os.path.isdir(p) or os.path.islink(p):
        return
    for d, dirs, _ in os.walk(p):
        for x in [d] + [os.path.join(d, n) for n in dirs]:
            try:
                if not os.path.islink(x):
                    os.chmod(x, 0o700)
            except OSError:
                pass
    shutil.rmtree(p, ignore_errors=True)


def generations(d):
    """Complete copies in a stash folder, newest first: g-<time ns> folders with a manifest
    (written last, so a copy that was cut short has none)."""
    try:
        names = os.listdir(d)
    except OSError:
        return []
    gens = [n for n in names if n.startswith("g-") and n[2:].isdigit()
            and os.path.isfile(os.path.join(d, n, "manifest.json"))]
    return [os.path.join(d, n) for n in sorted(gens, key=lambda n: -int(n[2:]))]


def current(kind, session_id, base=None):
    """The newest complete copy, or None."""
    try:
        d = path(kind, session_id, base)
    except StashError:
        return None
    gens = generations(d)
    if gens:
        return gens[0]
    # the first layout (never released): the copy right in the session folder
    return d if os.path.isfile(os.path.join(d, "manifest.json")) else None


def save(rec, base=None, now=None):
    """Copy the record's files into a new generation of its stash; older ones are removed once
    it's complete, so there's always a complete copy. Returns the stash folder."""
    srcs = sources(rec)
    dest = path(rec["kind"], rec["id"], base)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    gen = os.path.join(dest, f"g-{time.time_ns()}")
    tmp = f"{gen}.tmp"
    items = []
    try:
        os.makedirs(tmp, mode=0o700)
        for i, src in enumerate(srcs):
            name = f"{i}-{os.path.basename(src.rstrip(os.sep))}"
            target = os.path.join(tmp, name)
            if os.path.isdir(src):
                shutil.copytree(src, target, symlinks=True)
            else:
                shutil.copy2(src, target)
            items.append({"name": name, "src": src, "dir": os.path.isdir(src), "size": tree_size(target)})
        with open(os.path.join(tmp, "manifest.json"), "w") as f:
            json.dump({"kind": rec["kind"], "id": rec["id"], "cwd": rec.get("cwd"),
                       "stashed_at": now or time.time(), "items": items}, f)
        os.rename(tmp, gen)
    except (OSError, shutil.Error) as e:
        rmtree(tmp)
        raise StashError(f"couldn't copy it: {e}")
    mine = int(os.path.basename(gen)[2:])
    for n in os.listdir(dest):
        p = os.path.join(dest, n)
        older = n.startswith("g-") and n[2:].isdigit() and int(n[2:]) < mine
        abandoned = n.endswith(".tmp") and stale(p)  # a copy that was cut short long ago
        if older or abandoned:
            rmtree(p)
    return dest


def stale(p, age=3600):
    try:
        return time.time() - os.stat(p).st_mtime > age
    except OSError:
        return False


def manifest(kind, session_id, base=None):
    gen = current(kind, session_id, base)
    if not gen:
        return None
    try:
        with open(os.path.join(gen, "manifest.json")) as f:
            m = json.load(f)
    except (OSError, ValueError):
        return None
    if not (isinstance(m, dict) and isinstance(m.get("items"), list)):
        return None
    m["dir"] = gen
    return m


def size(kind, session_id, base=None):
    m = manifest(kind, session_id, base)
    return sum(i.get("size") or 0 for i in m["items"]) if m else 0


def has_main(rec, base=None):
    """Does the stash hold the record's main conversation file?"""
    m = manifest(rec["kind"], rec["id"], base)
    return bool(m and any(i.get("src") == rec.get("files") for i in m["items"]))


def put_back(copy, dest, done, notes):
    """Copy what's missing from `copy` (a file, link or folder) to `dest`, file by file; never
    replaces anything. A file is copied under a temporary name and then renamed, so a failed
    copy leaves nothing half-written behind."""
    if os.path.islink(copy):
        if not os.path.lexists(dest):
            os.symlink(os.readlink(copy), dest)
            done.append(dest)
        return
    if os.path.isdir(copy):
        if os.path.islink(dest) or (os.path.lexists(dest) and not os.path.isdir(dest)):
            notes.append(f"{dest} isn't a plain folder any more; left it alone")  # never write through a link
            return
        made = False
        if not os.path.lexists(dest):
            try:
                os.mkdir(dest, 0o700)
                os.chmod(dest, 0o700)  # whatever the umask: its contents go in next
                made = True
            except FileExistsError:  # made meanwhile: fine if it's a real folder
                if os.path.islink(dest) or not os.path.isdir(dest):
                    notes.append(f"{dest} isn't a plain folder any more; left it alone")
                    return
        try:
            for n in sorted(os.listdir(copy)):
                put_back(os.path.join(copy, n), os.path.join(dest, n), done, notes)
        finally:
            if made:  # as it was, not as the umask says; last, in case that's read-only
                os.chmod(dest, stat.S_IMODE(os.stat(copy).st_mode))
        return
    if os.path.lexists(dest):
        if os.path.isfile(dest) and not os.path.islink(dest) and os.path.getsize(dest) < os.path.getsize(copy):
            notes.append(f"{dest} is smaller than its backup; kept the existing file")
        return
    tmp = f"{dest}.ainav-restore-{os.getpid()}"
    try:
        shutil.copy2(copy, tmp)
        try:
            os.link(tmp, dest)  # fails if something made dest meanwhile: that one wins
        except FileExistsError:
            notes.append(f"{dest} appeared while restoring; kept it")
            return
        except OSError:  # no hard links here (exFAT, some network filesystems)
            try:  # still never replaces (creating it fails if it exists), and private until done
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                notes.append(f"{dest} appeared while restoring; kept it")
                return
            try:
                with os.fdopen(fd, "wb") as out, open(tmp, "rb") as src:
                    shutil.copyfileobj(src, out)
                shutil.copystat(tmp, dest)
            except OSError:
                os.remove(dest)  # ours and incomplete: don't let it block the next try
                raise
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    done.append(dest)


def restore(rec, base=None):
    """Put back what the agent lost. Returns (restored paths, notes about files left alone)."""
    m = manifest(rec["kind"], rec["id"], base)
    if not m:
        return [], []
    done, notes = [], []
    for item in m["items"]:
        src, copy = item.get("src"), os.path.join(m["dir"], str(item.get("name")))
        if not (isinstance(src, str) and os.path.lexists(copy)) or not inside(src, rec["kind"]):
            continue
        try:
            os.makedirs(os.path.dirname(src), exist_ok=True)
            put_back(copy, src, done, notes)
        except (OSError, shutil.Error) as e:
            raise StashError(f"couldn't put back {src}: {e}")
    return done, notes


def remove(kind, session_id, base=None):
    try:
        d = path(kind, session_id, base)
    except StashError:
        return
    if os.path.isdir(d):
        rmtree(d)
