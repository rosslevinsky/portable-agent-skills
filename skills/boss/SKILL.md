---
name: boss
description: "Coordinate the other Claude Code sessions on this machine, one per tmux tab: survey them, settle who owns what, keep a state file and a decision log, report sessions that look hung, and close tabs by handoff. The boss role itself is a file loaded at launch; this skill holds the procedures and runs only in a session started as the boss; elsewhere it stops and says how to start one. Use when the user invokes /boss, or says 'survey the tabs', 'what is every tab doing', 'close tab N into tab M', or when the boss session starts or has just been cleared. Argument: none (orient), survey, or handoff."
---

# Boss

The boss session watches the other sessions' tmux tabs, settles ownership, passes messages
and reports to the user. Its rules are in `role.md` beside this file; this skill is the
procedures it runs.

_Classification: Runtime-limited — it needs Claude Code running in tmux on Linux or macOS. It
reads Claude Code's per-session files, which no other runtime writes. It also needs Python 3 for the bundled `boss.py`. Where tmux,
Python 3 or Claude Code's sessions folder is missing, say which and stop._

_Progress: bounded — the one sub-agent this skill may start reads a batch of pane captures
and returns one line per tab; there is nothing long-running to watch._

> **Claude adapter:** list peer sessions with the ListAgents tool and message them with
> SendMessage. A session's messaging name and busy or idle state come from ListAgents.

`<skill>` below means this skill's installed folder, for example `~/.claude/skills/boss`.
When `CLAUDE_CONFIG_DIR` is set, `~/.claude/boss/` below means `boss/` under that folder.

## Step 0 — Check how this session was started

Do this first on every run, whatever the argument. The role belongs in the system prompt,
which Claude Code takes only at launch and which survives `/clear` and compaction. The user
starts the boss in a tmux tab with `python3 <skill>/boss.py start`, which runs
`claude -n boss --append-system-prompt-file <skill>/role.md "/boss"` from the home folder.

Run `python3 <skill>/boss.py check-start`. It finds this session's record in Claude Code's
sessions folder (`~/.claude/sessions/`, or under `CLAUDE_CONFIG_DIR`) and reads the command
line the process was started with. Exit 0: that command line names a file holding the role,
the messaging name is `boss`, and no boss started earlier is still running. Exit 1: it
prints what is wrong and either the tab where the boss already runs or the command to start
it. Exit 3: it could not find or read this session, and prints the command in case.

The second signal is your system prompt: it contains "You are the **boss session**".

- **Both pass:** go on, and tell the user any `warning:` line. Each names another session
  holding the messaging name `boss`.
- **Exit 1, or the sentence is missing: stop.** Show the user the script's output and run no
  procedure. A missing sentence with exit 0 means the flag was added on a resume: tell the
  user that a `/clear` loads the role, or that they can exit and run
  `python3 <skill>/boss.py start`. The sentence present with the flag reported missing
  means a resume dropped the flag: the role goes at the next `/clear`.
- **Exit 3:** decide on the system prompt alone, and say the script could not check. When
  you stop, show its output, which holds the command.

Continue without the role only when the user, after the stop, says plainly to go on anyway.
Then read `role.md` and follow it, and say the role ends at the next `/clear`.

This skill does not bring sessions back after a reboot; a tool that restores tmux, such as
tmux-resurrect, does that. Two facts decide whether the boss comes back as the boss. A
resumed session keeps the system prompt it last ran with only until its next `/clear` or
compaction; after that it uses what the resume command passed. So **a session started with a
role file must be resumed with the same flag**, or it loses the role at its next `/clear`. A
flag added on a resume reaches the session only after that point. `references/checks.md` has
the test that showed both, to repeat on a new machine or a new Claude Code version.

## Step 1 — Orient (no argument)

1. Read `~/.claude/boss/state.md`. If it is missing, this is the first run: create it from
   `references/state-template.md` at the end of this step.
2. Survey (Step 2).
3. Run `python3 <skill>/boss.py log show --open`, which lists every decision not yet marked
   done, acknowledged or not. Find each owner in the survey by messaging name, not tab
   number, and check its own evidence (its commits, files, pull request state). Where it
   shows the work done, run `log done <ID> --evidence "<what you checked>"`; never conclude
   that from the log alone. A decision showing `sent=-` whose work the evidence does not
   show may never have gone out: send it again under the same ID, then `log sent <ID>`.
4. Tell the user what changed since `state.md` was last written: tabs opened or closed, tab
   numbers that moved, work that finished, anything waiting on them. Then rewrite
   `state.md`.

## Step 2 — Survey

1. Run `python3 <skill>/boss.py snapshot` and `python3 <skill>/boss.py hangcheck`, then read
   `~/.claude/boss/snapshot.json` and `~/.claude/boss/hangs.json`. The snapshot maps each
   tab to its session: tab number, window name, folder, session ID, messaging name, state
   and role file. A tab with no live session is listed with an empty session.
2. For each tab, `tmux capture-pane -p -J -t <session>:<N> -S -60`, ignoring blank lines.
   With more than about eight tabs, have a sub-agent read the captures and return one line
   per tab, so the captures stay out of your context.
3. Match messaging names and busy or idle state to tabs by window ID (`@N`).
4. If tab colors are set by a hook, `tmux show -w -t <session>:<N> window-status-style`
   gives each tab's color.
5. The machine's load: `nproc`, `free -g`, `df -h ~`, `uptime`.

Look for these:

- **A fork view.** The user's typing goes to the fork while messages go to the main
  conversation, and both end up relaying.
- **Stale tab numbers.** With tmux's `renumber-windows` on, closing a tab renumbers every
  tab after it. Messaging names stay the same.
- **Text typed but not sent** in a tab's input box.
- **A permission prompt** blocking a tab.
- **A possible hang** listed in `hangs.json`. Report it; never restart it.

Report one line per tab: number, window name, what it is doing, what it waits on.

## Step 3 — State file and decision log

The state file's sections are in `references/state-template.md`. Rewrite it in full each
time.

Every decision goes through the log, in this order:

```bash
python3 <skill>/boss.py log add --to "<tab N, window name, messaging name>" --decision "<text>"
# prints an ID; send the decision with that ID in the message, then:
python3 <skill>/boss.py log sent <ID>
python3 <skill>/boss.py log ack <ID>      # when the owner acknowledges, quoting the ID
python3 <skill>/boss.py log done <ID> --evidence "<commit, file or PR state checked>"
```

The log records what was decided, who it went to, when it was sent, when it was
acknowledged, and when the owner's evidence showed it done. It is append-only; nothing
edits a line.

## Step 4 — Handoff and closing a tab (argument: handoff)

1. The user approves the handoff.
2. The leaving tab writes a handoff file in a repository: duties, worktrees with local and
   origin heads, test commands, review history, tickets, standing rules. It copies anything
   worth keeping out of its scratchpad, which is deleted when the tab closes.
3. It checks that every worktree it owns is clean and pushed, and commits only its own paths.
4. It messages the receiving tab with the commit hash. The receiving tab reads the file and
   confirms to the boss.
5. Check the commit and the worktrees yourself. Tell any tab that shared a duty with the
   leaving tab who its new partner is. Send `/exit` to the leaving tab
   (`tmux send-keys -t <session>:<N> '/exit' Enter`), check its pane is back at a shell
   prompt, then `tmux kill-window -t <session>:<N>`.

## The hang check

`hangcheck` rewrites `hangs.json` with every session marked busy whose transcript has not
changed for 30 minutes (`--minutes` changes it) or cannot be found, and prints each one. It
calls no model and only reports: a long tool run also leaves a transcript unchanged. Every
survey runs it. To hear of a hang between surveys, run it on a timer from the boss session;
it needs no cron line.
