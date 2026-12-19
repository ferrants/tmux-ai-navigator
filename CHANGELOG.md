# Changelog

## Unreleased

- Fix: resuming with `@ainav-resume-claude-flags` (or grok's) typed the flags between `--resume`
  and the session id, so Claude tried to resume the flag. The flags now go first:
  `claude --dangerously-skip-permissions --resume <id>`.

## 0.2.0

- Bringing sessions back: the watcher keeps a list of the agent sessions running in tmux, and
  the ones that were running when tmux stopped (a reboot, `kill-server`) show up in the
  picker's new **asleep** tab. `enter` resumes one in a new window in its old tmux session and
  folder (`claude --resume`, `codex resume`, `grok --resume`), `ctrl-x` twice forgets it.
  `@ainav-resume-<agent>-flags` adds your usual flags. Also `tmux-ai-nav asleep`, `resume`
  and `forget`. The watcher now runs with `@ainav-notify 'off'` too (it just doesn't notify).
- Hibernate: `ctrl-x` twice on an idle session (or `tmux-ai-nav hibernate --pane`) copies its
  conversation files to `~/.local/share/tmux-ai-navigator/stash/`, stops the agent and keeps
  it in the asleep tab. Resuming puts back any file the agent's cleanup removed meanwhile.
- grok: sessions of xAI's grok TUI are listed next to Claude's and Codex's (marked `gk`), with
  status (working, waiting for a tool permission, idle), the generated title, the preview,
  done tracking and notifications. Read from `~/.grok` (`$GROK_HOME`); nothing to set up.
- Memory: `@ainav-memory 'on'` adds each agent's resident memory to its row (orange from 2G),
  and the preview shows it with the agent's child processes. Read from `/proc` on Linux and
  `ps` on macOS. `tmux-ai-nav list --memory` and `demo --memory` too.
- Background shells: `$` (or `$3`) next to the project when Claude's Bash tool has shells still
  running, found in the process tree whatever the session's status; the preview lists their
  commands and how long they've run. The `$` status icon for idle-with-a-shell is now `○`.
- `▸` at the left edge marks the pane you opened the picker from (was "(here)" after the
  title), and `↩` (where `prefix A` goes) moved there too.
- Loops: a `↻` marks Claude sessions with a scheduled loop (`CronCreate` jobs and `/loop`
  wakeups, replayed from the transcript), and the preview lists each one's schedule and prompt.
  Transcripts are now scanned in chunks, so a first scan stays small in memory.
- Pins: `ctrl-t` in the picker or `prefix P` (`@ainav-pin-key`) keeps a session in a PINNED
  section at the top until you unpin it, even after you reply. Pins survive tmux restarts.
- Tabs: `tab` now switches between all, the tmux session and the project (git repo) you
  opened the picker from, each with its own search and cursor. The status filters it used to
  cycle are gone; the sections already put waiting and working sessions first.
- "↺ back": after a jump, the picker reopens (within `@ainav-resume` minutes, default 10) on
  the view you left, with the cursor on the next row, if you'd searched, changed tab,
  expanded "older" or grouped. `@ainav-default-tab` picks the tab to open on otherwise.
- Search also matches the preview's last prompt and reply, highlighted in the preview.
- The preview renders markdown: tables, lists, headings, bold, inline code, code blocks,
  quotes and links.
- `prefix A` (`@ainav-last-key`): back to the agent pane you were on before, across sessions
  and windows; press again to bounce between the two. Marked `↩` in the picker.
- Codex CLI sessions: every Codex TUI in a tmux pane is listed with Claude's, with status
  (working, waiting for an approval, done), title, timing, preview, later flags and
  notifications. No setup: status is read from the pane title Codex keeps, the conversation
  from Codex's thread database and log.
- Notification sounds: `@ainav-notify-sound 'soft'` (now what `on` means) plays a short,
  quiet built-in chime instead of the desktop's sound theme; `system` keeps the old sounds.
  New `@ainav-notify-volume` (0-100).
- `tmux-ai-nav watch --test done|waiting` sends a sample notification with your settings.

## 0.1.0

First release.

- Picker of Claude Code sessions across all tmux sessions and windows, grouped into needs
  you (waiting, done since you last looked, flagged for later), working, today and older,
  with a preview of the last prompt and reply, search, filters, grouping by project, and a
  jump to the pane.
- Popup on tmux 3.2+, temporary window on tmux 3.0 and 3.1.
- Notifications when a session finishes or needs you: tmux message, desktop, terminal
  (OSC 777), bell, sounds, or a custom command.
- Extras command hook for your own badges, titles, preview lines and search text.
- Linux and macOS.
- `tmux-ai-nav demo` with made-up sessions.
