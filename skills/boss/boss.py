#!/usr/bin/env python3
"""The boss session's scripts: start, start check, snapshot, hang check and decision log.

Stdlib only, no model calls. ``snapshot``, ``hangcheck`` and ``check-start`` read Claude
Code's per-session files in ``~/.claude/sessions/``, and ``snapshot`` and ``check-start``
read tmux; none of them reads the ``*.key`` files in that folder, which hold peer tokens.
The only glob over that folder is ``*.json``.

One writer per file:

* ``snapshot`` writes ``snapshot.json``. The boss never edits it.
* ``hangcheck`` writes ``hangs.json``. The boss never edits it.
* ``log`` appends to ``decisions.jsonl``. Nothing rewrites that file.
* ``start`` writes nothing. It starts the boss session itself, by becoming ``claude``.
* ``check-start`` writes nothing. It says whether the session running it was started as
  the boss, and names any other session holding the messaging name ``boss``.
* The state file, ``state.md``, is written by the boss session alone. No command here
  touches it.

    python3 boss.py start
    python3 boss.py check-start
    python3 boss.py snapshot
    python3 boss.py hangcheck [--minutes 30]
    python3 boss.py log add --to NAME --decision TEXT
    python3 boss.py log sent ID | log ack ID | log done ID --evidence TEXT
    python3 boss.py log show [--open]
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Folders, each overridable so a test or a second machine layout can point elsewhere.
HOME = Path.home()


def claude_dir() -> Path:
    """Claude Code's own folder: ``CLAUDE_CONFIG_DIR`` when set, else ``~/.claude``."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")


# All three follow the one folder role.md and SKILL.md name, so the script and the skill always
# read the same files. A second override here would let them disagree.
def boss_home() -> Path:
    return claude_dir() / "boss"


def sessions_dir() -> Path:
    return claude_dir() / "sessions"


def projects_dir() -> Path:
    return claude_dir() / "projects"


IS_WINDOWS = os.name == "nt"
TMUX_PANE_FORMAT = "\t".join([
    "#{session_name}", "#{window_index}", "#{window_name}", "#{window_id}",
    "#{pane_id}", "#{pane_current_path}", "#{pane_current_command}",
])
PANE_FIELDS = ("tmux_session", "window_index", "window_name", "window_id",
               "pane_id", "pane_path", "pane_command")


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def write_atomic(path: Path, text: str) -> None:
    """Replace ``path`` in one step, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# --------------------------------------------------------------------------- #
# reading Claude Code's session files and tmux
# --------------------------------------------------------------------------- #

def read_sessions(folder: Path | None = None) -> list[dict]:
    """Every ``<pid>.json`` in the sessions folder that parses as an object.

    The glob is ``*.json`` and nothing wider: the same folder holds ``<pid>.<hash>.key``
    files with peer tokens, and no command here may open one.
    """
    folder = folder or sessions_dir()
    out = []
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data["_file"] = path.name
            out.append(data)
    return out


def pane_of(session: dict) -> str | None:
    """The tmux pane id from a session's ``tmux`` field, ``main:@11.%11`` -> ``%11``."""
    value = session.get("tmux")
    if not isinstance(value, str) or "%" not in value:
        return None
    return "%" + value.rsplit("%", 1)[1]


def pid_alive(pid) -> bool:
    # Never on Windows: there os.kill(pid, 0) terminates the process instead of probing it.
    if IS_WINDOWS or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def linux_start_time(pid) -> str | None:
    """Field 22 of ``/proc/<pid>/stat``, the process's start time, or None without /proc."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # The command name, in parentheses, may hold spaces; the fields after it do not.
    fields = stat[stat.rfind(")") + 2:].split()
    return fields[19] if len(fields) > 19 else None


def process_name(pid) -> str | None:
    """The program name ``ps`` gives for a pid, or None where it cannot say."""
    if shutil.which("ps") is None:
        return None
    result = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL)
    name = result.stdout.strip()
    return os.path.basename(name) if result.returncode == 0 and name else None


def session_alive(session: dict, start_of=None, name_of=None, argv_of=None) -> bool:
    """Whether the process that wrote this session record is still that process.

    A record can outlive its process, and after a reboot its pid can belong to another
    program. Where /proc gives a start time, it must equal the record's ``procStart``.
    Without /proc, as on macOS, the process must at least be Claude Code: named ``claude``,
    or named ``node`` with Claude Code as the script it runs (an npm install runs
    ``node .../@anthropic-ai/claude-code/cli.js``). The script is the words after ``node`` up
    to the first ending ``.js`` or ``/claude``, because ``ps`` splits a path with a space in
    it; a later argument that merely names a claude path does not count.
    """
    pid = session.get("pid")
    if not pid_alive(pid):
        return False
    started = (start_of or linux_start_time)(pid)
    if started is None:
        name = (name_of or process_name)(pid)
        if name == "claude":
            return True
        words = " ".join((argv_of or launch_argv)(pid)).split()
        # The native install's binary is named by its version, such as 2.1.346.
        if re.fullmatch(r"\d+(\.\d+)+", name or "") and words and \
                Path(words[0]).name == "claude":
            return True
        if name != "node":
            return False
        end = next((i for i, w in enumerate(words[1:], 1)
                    if w.endswith(".js") or w.endswith("/claude")), None)
        if end is None:
            return False
        script = " ".join(words[1:end + 1])
        return "@anthropic-ai/claude-code/" in script or script.endswith("/claude")
    return str(session.get("procStart")) == started


def parse_panes(text: str) -> list[dict]:
    panes = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != len(PANE_FIELDS):
            continue
        panes.append(dict(zip(PANE_FIELDS, parts)))
    return panes


def run_tmux(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)


def list_panes() -> list[dict]:
    """Every tmux pane. Raises when tmux fails, so a snapshot never reports no tabs."""
    result = run_tmux(["list-panes", "-a", "-F", TMUX_PANE_FORMAT])
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"tmux exited {result.returncode}")
    return parse_panes(result.stdout)


def launch_argv(pid) -> list[str]:
    """The command line a live process was started with, or ``[]`` when unreadable.

    ``/proc`` keeps argument boundaries; ``ps`` (macOS) does not, so a path with a space
    in it arrives split, and ``role_file_of`` rejoins it.
    """
    if not isinstance(pid, int):
        return []
    proc = Path(f"/proc/{pid}/cmdline")
    try:
        raw = proc.read_bytes()
        return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    except OSError:
        pass
    if shutil.which("ps") is None:
        return []
    result = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL)
    return result.stdout.split() if result.returncode == 0 else []


def flag_value(argv: list[str], *names: str) -> str | None:
    for i, arg in enumerate(argv):
        for name in names:
            if arg == name and i + 1 < len(argv):
                return argv[i + 1]
            if arg.startswith(name + "="):
                return arg[len(name) + 1:]
    return None


def role_file_of(argv: list[str], cwd: str | None) -> str | None:
    """The ``--append-system-prompt-file`` a session was launched with, made absolute.

    The survey reports it, because a role session resumed without the flag loses its role
    at its next ``/clear``.
    """
    value = flag_value(argv, "--append-system-prompt-file")
    if not value:
        return None

    def absolute(text: str) -> Path:
        path = Path(text).expanduser()
        return Path(cwd) / path if not path.is_absolute() and cwd else path

    # ``ps`` splits a path with a space in it. Rejoin the words after the flag, in either
    # of its two forms, and keep the longest result that names a file. A word starting with
    # a hyphen may be part of the path ("OneDrive - Work"), so it does not end the search.
    best = absolute(value)
    for i, arg in enumerate(argv):
        if arg == "--append-system-prompt-file":
            rest = argv[i + 1:]
            break
        if arg.startswith("--append-system-prompt-file="):
            rest = [value, *argv[i + 1:]]
            break
    else:
        rest = []
    if rest:
        for n in range(2, len(rest) + 1):
            candidate = absolute(" ".join(rest[:n]))
            try:
                if candidate.is_file():
                    best = candidate
            except OSError:  # a join of prompt words can be too long a name: not this file
                continue
    return str(best)


# --------------------------------------------------------------------------- #
# snapshot
# --------------------------------------------------------------------------- #

def pane_columns(pane: dict) -> dict:
    return {
        "tmux_session": pane["tmux_session"],
        "tab": int(pane["window_index"]) if pane["window_index"].isdigit() else None,
        "window_name": pane["window_name"],
        "window_id": pane["window_id"],
        "pane_id": pane["pane_id"],
        "pane_command": pane["pane_command"],
    }


def build_rows(sessions: list[dict], panes: list[dict], argv_of=None, alive=None) -> dict:
    argv_of, alive = argv_of or launch_argv, alive or session_alive
    by_pane = {p["pane_id"]: p for p in panes}
    rows, unmatched, used = [], [], set()
    for s in sessions:
        if not alive(s):
            continue
        pane = by_pane.get(pane_of(s) or "")
        argv = argv_of(s.get("pid"))
        entry = {
            "session_id": s.get("sessionId"),
            "folder": s.get("cwd"),
            "messaging_name": s.get("name"),
            "status": s.get("status"),
            "pid": s.get("pid"),
            "role_file": role_file_of(argv, s.get("cwd")),
        }
        if pane is None:
            unmatched.append(entry)
            continue
        used.add(pane["window_id"])
        rows.append({**entry, **pane_columns(pane)})
    # A tab with no live session is still open: a shell, or a Claude that exited. One row
    # per such tab, from its first pane.
    for pane in panes:
        if pane["window_id"] not in used:
            used.add(pane["window_id"])
            rows.append({"session_id": None, "folder": pane["pane_path"],
                         "messaging_name": None, "status": None, "pid": None,
                         "role_file": None, **pane_columns(pane)})
    rows.sort(key=lambda r: (r["tmux_session"], r["tab"] if r["tab"] is not None else -1))
    return {"written_at": now_iso(), "rows": rows, "not_in_tmux": unmatched}


def cmd_snapshot(args) -> int:
    try:
        panes = list_panes()
    except RuntimeError as err:
        print(f"boss snapshot: tmux list-panes failed: {err}", file=sys.stderr)
        return 1
    snap = build_rows(read_sessions(), panes)
    target = boss_home() / "snapshot.json"
    write_atomic(target, json.dumps(snap, indent=2) + "\n")
    print(f"boss snapshot: {len(snap['rows'])} tab(s) -> {target}")
    return 0


# --------------------------------------------------------------------------- #
# start check
# --------------------------------------------------------------------------- #

# role.md has a line that starts with this sentence; a test pins it there. The check reads
# the file a session was launched with for that line, so a copy of the role in another folder
# still counts, and SKILL.md, which quotes the sentence mid-line, does not.
ROLE_MARKER = "You are the **boss session**"
BOSS_NAME = "boss"
# Not resolved: through an install's link, so a running boss's recorded role path still names
# the role after the link is moved to a new version and the old one is deleted.
# absolute(), not abspath(): it keeps a "..", which only the filesystem may apply after a link.
SKILL_DIR = Path(__file__).absolute().parent


def parent_pid(pid: int) -> int | None:
    """A process's parent: field 4 of ``/proc/<pid>/stat``, or ``ps`` where /proc is absent."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        fields = stat[stat.rfind(")") + 2:].split()
        return int(fields[1]) if len(fields) > 1 else None
    except (OSError, ValueError):
        pass
    if shutil.which("ps") is None:
        return None
    result = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL)
    try:
        return int(result.stdout.strip()) if result.returncode == 0 else None
    except ValueError:
        return None


def own_session(sessions: list[dict], start: int, parent_of=None, alive=None) -> dict | None:
    """The session record of the Claude Code process this script runs under.

    Claude Code runs a command through a shell, so the session's pid is an ancestor of
    this process, not its parent. The walk stops at pid 1 and after 64 steps. Only live
    records count: after a reboot a stale record's pid can belong to the shell in between.
    """
    parent_of, alive = parent_of or parent_pid, alive or session_alive
    by_pid = {s.get("pid"): s for s in sessions
              if isinstance(s.get("pid"), int) and alive(s)}
    pid: int | None = start
    for _ in range(64):
        if pid is None or pid <= 1:
            return None
        if pid in by_pid:
            return by_pid[pid]
        pid = parent_of(pid)
    return None


def exact_argv() -> bool:
    """Whether command lines come from ``/proc``, with argument boundaries kept."""
    return Path("/proc/self/cmdline").exists()


def peer_has_role(role_file: str | None, role_check=None, exact=None) -> bool:
    """For another session: its role file holds the role, or is gone since it was loaded.

    A running boss keeps a role it loaded at launch even after the file is moved or
    deleted, so a missing file must not let a second boss start.
    """
    if not role_file:
        return False
    if (role_check or has_role)(role_file):
        return True
    if os.path.exists(role_file):
        return False
    # From /proc the flag is real, so any missing file was loaded. From ps a prompt that merely
    # mentions the flag can look like one, so there only a file named like the skill's counts.
    return (exact or exact_argv)() or Path(role_file).name == "role.md"


def same_file(a: Path, b: Path) -> bool:
    """Whether two paths are one file; a path gone in between (a session exiting) is not."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def has_role(role_file: str | None) -> bool:
    # The path comes from another process's command line, which on macOS can be prompt text.
    # Follow links first, then open only a regular file that is not a session's .key file,
    # which holds a peer token; a pipe or device could block the read.
    if not role_file:
        return False
    try:
        path = Path(os.path.realpath(role_file))
        if path.suffix.lower() == ".key" or not path.is_file():  # macOS ignores case
            return False
        # A hard link to a token has another name: compare identity with each .key file,
        # by its name only, never its contents.
        if any(same_file(path, key) for key in sessions_dir().glob("*.key")):
            return False
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.startswith(ROLE_MARKER) for line in text.splitlines())


def start_command() -> str:
    """The command that starts the boss. Never a ``boss`` found on PATH: an alias is not
    on PATH, so what that finds may be some other program of the same name. It carries this
    session's ``CLAUDE_CONFIG_DIR``, which a new tab's shell may not have: set by an alias or
    on one command line, it is in this session alone, and without it the boss would start
    against another folder's sessions and files."""
    cmd = f"python3 {shlex.quote(str(SKILL_DIR / 'boss.py'))} start"
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    # realpath, as start uses: a link followed by ".." must name the same folder.
    return f"CLAUDE_CONFIG_DIR={shlex.quote(os.path.realpath(config))} {cmd}" if config else cmd


def claude_finds_skill(skill_dir: Path | None = None) -> bool:
    """Whether Claude Code, started in the home folder, finds this skill at startup: in its
    own folder's ``skills/`` or the home folder's ``.claude/skills/``. A project's
    ``.claude/skills/`` below home loads only once Claude touches a file there, after the
    first ``/boss`` prompt has already failed."""
    here = os.path.realpath((skill_dir or SKILL_DIR).parent)
    return any(os.path.realpath(d) == here
               for d in (claude_dir() / "skills", HOME / ".claude" / "skills"))


def project_of(skill_dir: Path) -> Path | None:
    """The folder whose ``.claude/skills/`` holds this skill, which ``--add-dir`` makes Claude
    Code load at startup; None for a copy in no ``.claude/skills/`` folder."""
    skills = skill_dir.parent
    return skills.parent.parent if skills.name == "skills" and skills.parent.name == ".claude" \
        else None


def launch_command(role: Path | None = None, add_dir: Path | None = None) -> list[str]:
    """What ``start`` runs: Claude Code named boss, with the role in its system prompt.
    ``--add-dir`` takes several folders, so it comes before an option that ends its list,
    never just before the prompt."""
    role = role or SKILL_DIR / "role.md"
    extra = ["--add-dir", str(add_dir)] if add_dir else []
    return ["claude", "-n", BOSS_NAME, *extra, "--append-system-prompt-file", str(role), "/boss"]


def pane_holds(pane_id: str, pid, parent_of=None) -> bool:
    """Whether this tmux server's pane runs ``pid``: pane ids repeat across tmux servers."""
    result = run_tmux(["display-message", "-p", "-t", pane_id, "#{pane_pid}"])
    if result.returncode != 0 or not result.stdout.strip().isdigit():
        return False
    holder, step = int(result.stdout.strip()), pid
    for _ in range(64):
        if step == holder:
            return True
        if not isinstance(step, int) or step <= 1:
            return False
        step = (parent_of or parent_pid)(step)
    return False


def where(s: dict, panes: list[dict] | None = None, holds=None) -> str:
    """A session as a person finds it: its tab and window name when tmux knows the pane."""
    pane = next((p for p in panes or [] if p["pane_id"] == pane_of(s)), None)
    if pane and not (holds or pane_holds)(pane["pane_id"], s.get("pid")):
        pane = None
    tab = (f"tab {pane['window_index']} ({pane['window_name']}) in tmux session "
           f"{pane['tmux_session']}" if pane else f"tmux {s.get('tmux') or '-'}")
    return f"{tab}, pid {s.get('pid')}, folder {s.get('cwd') or '-'}"


def panes_or_none() -> list[dict]:
    try:
        return list_panes() if shutil.which("tmux") else []
    except (RuntimeError, OSError):
        return []


def start_key(s: dict) -> tuple:
    """Sorts sessions oldest first: by ``startedAt``, then by pid; a missing time sorts last."""
    at = s.get("startedAt")
    pid = s.get("pid")
    return (at if isinstance(at, (int, float)) else float("inf"),
            pid if isinstance(pid, int) else 0)


def started_first(a: dict, b: dict) -> bool:
    return start_key(a) < start_key(b)


def start_report(me: dict, sessions: list[dict], argv_of=None, alive=None,
                 role_check=None, panes=None) -> tuple[list[str], list[str], list[dict]]:
    """What is wrong with how ``me`` was started, and what other sessions hold the name boss.

    Returns three lists. Problems make the check fail: this session is not the boss.
    Warnings name other live sessions holding the name boss that are not an older boss;
    they do not make it fail, because the boss reports them rather than stopping for them.
    Bosses holds the oldest session started as the boss, if it is older than this one or
    this one was not started right; otherwise it is empty.

    Of two sessions both started as the boss, the older is the boss and the newer fails,
    so the two never both rewrite state.md or resend the same decisions. An unreadable
    command line, this session's or a peer's, is reported as unreadable, never as a
    missing role.
    """
    argv_of, alive = argv_of or launch_argv, alive or session_alive
    role_check = role_check or has_role
    problems, warnings, bosses = [], [], []
    argv = argv_of(me.get("pid"))
    role = role_file_of(argv, me.get("cwd"))
    if argv and not role:
        problems.append("It was started without --append-system-prompt-file, so the boss "
                        "role was not loaded at launch. A role it still has from before a "
                        "resume, or one read in chat, is gone after the next /clear.")
    elif argv and not peer_has_role(role, role_check):
        problems.append(f"It was started with --append-system-prompt-file {role}, which is "
                        f"not the boss role: no line starts \"{ROLE_MARKER}\".")
    if me.get("name") != BOSS_NAME:
        problems.append(f"Its messaging name is {me.get('name')!r}, not {BOSS_NAME!r}, so "
                        "the other sessions cannot message it as the boss.")
    elif problems:
        problems.append("It holds the messaging name boss without the role, so messages "
                        "meant for the boss reach it. Exit it before you start the boss.")
    started_right = not problems
    unknown_older = False
    for s in sessions:
        if s.get("pid") == me.get("pid") or s.get("name") != BOSS_NAME or not alive(s):
            continue
        peer_argv = argv_of(s.get("pid"))
        if not peer_argv:
            warnings.append(f"Another session holds the messaging name boss, and its "
                            f"command line cannot be read to tell whether it has the role: "
                            f"{where(s, panes)}.")
            unknown_older = unknown_older or started_first(s, me)
        elif not peer_has_role(role_file_of(peer_argv, s.get("cwd")), role_check):
            warnings.append(f"Another session holds the messaging name boss without the "
                            f"boss role: {where(s, panes)}. Messages meant for the boss "
                            "may reach it. Rename it or exit it.")
        elif not started_right or started_first(s, me):
            bosses.append(s)
        else:
            warnings.append(f"Another session was also started as the boss, after this "
                            f"one: {where(s, panes)}. Its own check tells it to stop.")
    # Only the oldest is the boss; a newer one fails its own check, so never point at it.
    bosses = sorted(bosses, key=start_key)[:1]
    if started_right and bosses:
        problems.append("Another session was started as the boss before this one, and "
                        "there is one boss.")
    elif started_right and unknown_older:
        problems.append("Another session named boss started before this one, and its "
                        "command line cannot be read, so this check cannot tell which of "
                        "the two is the boss.")
    return problems, warnings, bosses


def cmd_check_start(args) -> int:
    """Exit 0: started as the boss. 1: not. 3: this session cannot be found or read."""
    sessions = read_sessions()
    me = own_session(sessions, os.getpid())
    if me is None:
        print("boss check-start: no record in the sessions folder belongs to a process "
              "above this one, so it cannot tell how this session was started.")
        # This process is under none of them, so a running boss is another session.
        running = sorted((s for s in sessions if s.get("name") == BOSS_NAME and session_alive(s)
                          and peer_has_role(role_file_of(launch_argv(s.get("pid")),
                                                         s.get("cwd")))), key=start_key)
        if running:
            print(f"The boss is already running: {where(running[0], panes_or_none())}. "
                  "Use that tab.")
            return 1
        print("If it was not started as the boss, start the boss in a new tmux tab with:")
        print("    " + start_command())
        return 3
    panes = panes_or_none()
    problems, warnings, bosses = start_report(me, sessions, panes=panes)
    argv = launch_argv(me.get("pid"))
    if problems:
        print("boss check-start: this session was not started as the boss.")
        for line in problems:
            print("- " + line)
        for s in bosses:
            print(f"The boss is already running: {where(s, panes)}. Use that tab.")
        if not bosses:
            # Only a session holding the name boss must go; an ordinary session keeps its work.
            first = "Exit this session, then start" if me.get("name") == BOSS_NAME else "Start"
            print(f"{first} the boss in a new tmux tab with:")
            print("    " + start_command())
    elif not argv:
        print(f"boss check-start: cannot read the command line of pid {me.get('pid')}, so "
              "it cannot tell whether this session was started with the boss role.")
        print("If it was not, start the boss in a new tmux tab with:")
        print("    " + start_command())
    else:
        print("boss check-start: this session was started as the boss, with "
              f"{role_file_of(argv, me.get('cwd'))}.")
    for line in warnings:
        print("warning: " + line)
    return 1 if problems else 3 if not argv else 0


def own_tty() -> str | None:
    """The terminal this process runs in, from whichever standard stream is one."""
    for fd in (0, 1, 2):
        try:
            return os.ttyname(fd)
        except (OSError, AttributeError):  # AttributeError: no ttyname on Windows
            continue
    return None


def cmd_start(args, execvp=None, sessions=None, alive=None) -> int:
    """Start the boss: refuse outside tmux or while a boss runs, else become ``claude``.

    ``exec`` and not a child process, so the running Claude Code's own command line holds
    the role flag, which is what ``check-start`` and a tmux restore read.
    """
    # TMUX alone can be left over from a server that has gone, or inherited by a shell outside
    # it; ask tmux about this pane by its own id.
    # Its terminal must be that pane's, or the variables were only inherited.
    pane = os.environ.get("TMUX_PANE")
    if not os.environ.get("TMUX") or not pane or shutil.which("tmux") is None or \
            run_tmux(["display-message", "-p", "-t", pane, "#{pane_id} #{pane_tty}"]
                     ).stdout.split() != [pane, own_tty()]:
        print("boss start: run this in a tmux tab; the boss works only inside tmux.",
              file=sys.stderr)
        return 2
    claude = shutil.which("claude")
    if claude is None:
        print("boss start: claude is not on PATH.", file=sys.stderr)
        return 2
    # Absolute, for a relative PATH entry, keeping any ".." for the filesystem to apply after a
    # link; not resolved, because the native install links claude to a file named by its
    # version, and macOS names the process after the path run.
    claude = str(Path(claude).absolute())
    role = SKILL_DIR / "role.md"
    if not has_role(str(role)):
        print(f"boss start: {role} is missing or is not the boss role.", file=sys.stderr)
        return 2
    add_dir = None
    if not claude_finds_skill():
        add_dir = project_of(SKILL_DIR)
        if add_dir is None:
            print(f"boss start: Claude Code does not load skills from {SKILL_DIR.parent}, so /boss "
                  f"would not run. Install the skills in {HOME / '.claude' / 'skills'}, where "
                  "install.py puts them by default, or in skills/ under CLAUDE_CONFIG_DIR.",
                  file=sys.stderr)
            return 2
    alive = alive or session_alive
    # Oldest first, so the tab named is the boss check-start keeps.
    for s in sorted(read_sessions() if sessions is None else sessions, key=start_key):
        if s.get("name") == BOSS_NAME and alive(s) and \
                peer_has_role(role_file_of(launch_argv(s.get("pid")), s.get("cwd"))):
            print(f"boss start: the boss is already running: {where(s, panes_or_none())}. "
                  "Use that tab.", file=sys.stderr)
            return 1
    # A relative folder would mean another folder after the chdir.
    if os.environ.get("CLAUDE_CONFIG_DIR"):  # realpath: a link followed by .. must stay put
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.realpath(os.environ["CLAUDE_CONFIG_DIR"])
    os.chdir(HOME)
    argv = launch_command(role, add_dir)
    (execvp or os.execvp)(claude, argv)
    return 0  # reached only when execvp is replaced, as in a test


# --------------------------------------------------------------------------- #
# hang check
# --------------------------------------------------------------------------- #

def find_transcript(session_id: str, root: Path | None = None) -> Path | None:
    root = root or projects_dir()
    matches = sorted(root.glob(f"*/{session_id}.jsonl")) if session_id else []
    return matches[0] if matches else None


def find_hangs(sessions, minutes: float, now: float, transcript_of=None, alive=None):
    transcript_of, alive = transcript_of or find_transcript, alive or session_alive
    hangs = []
    for s in sessions:
        if s.get("status") != "busy" or not alive(s):
            continue
        sid = s.get("sessionId") or ""
        path = transcript_of(sid)
        base = {"session_id": sid, "messaging_name": s.get("name"), "tmux": s.get("tmux"),
                "folder": s.get("cwd"), "pid": s.get("pid")}
        if path is None:
            hangs.append({**base, "why": "busy, and no transcript found"})
            continue
        try:
            idle = (now - path.stat().st_mtime) / 60
        except OSError:
            continue
        if idle >= minutes:
            hangs.append({**base, "transcript": str(path), "minutes_unchanged": int(idle),
                          "why": f"busy, transcript unchanged for {int(idle)} minutes"})
    return hangs


def cmd_hangcheck(args) -> int:
    import time
    hangs = find_hangs(read_sessions(), args.minutes, time.time())
    report = {"checked_at": now_iso(), "minutes": args.minutes, "possible_hangs": hangs}
    write_atomic(boss_home() / "hangs.json", json.dumps(report, indent=2) + "\n")
    # Report only. A session in the middle of a turn may still own a running process, so
    # restarting it from here could orphan or duplicate that work.
    for h in hangs:
        print(f"possible hang: {h['messaging_name']} ({h['tmux']}) {h['why']}")
    return 0


# --------------------------------------------------------------------------- #
# decision log
# --------------------------------------------------------------------------- #

def log_path() -> Path:
    return boss_home() / "decisions.jsonl"


def append_event(event: dict) -> None:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def read_events() -> list[dict]:
    try:
        text = log_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    events = []
    # Only "\n" ends a record. splitlines() would also split on U+2028 and its kin, which
    # a decision's text may hold literally, and drop that decision as broken JSON.
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


def fold(events: list[dict]) -> dict[str, dict]:
    """One record per request ID, from the append-only event lines."""
    records: dict[str, dict] = {}
    for ev in events:
        rid = ev.get("id")
        if not rid:
            continue
        if ev.get("event") == "decided":
            records[rid] = {"id": rid, "decision": ev.get("decision"), "to": ev.get("to"),
                            "decided": ev.get("at"), "sent": None, "acknowledged": None,
                            "done": None, "evidence": None}
        elif rid in records and ev.get("event") in ("sent", "acknowledged", "done"):
            records[rid][ev["event"]] = ev.get("at")
            if ev.get("evidence"):
                records[rid]["evidence"] = ev["evidence"]
    return records


def new_request_id() -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"B-{stamp}-{secrets.token_hex(2)}"


def cmd_log(args) -> int:
    if args.log_cmd == "add":
        rid = new_request_id()
        append_event({"event": "decided", "id": rid, "decision": args.decision,
                      "to": args.to, "at": now_iso()})
        print(rid)
        return 0
    if args.log_cmd in ("sent", "ack", "done"):
        if args.id not in fold(read_events()):
            print(f"boss log: no decision {args.id}", file=sys.stderr)
            return 2
        kind = {"sent": "sent", "ack": "acknowledged", "done": "done"}[args.log_cmd]
        event = {"event": kind, "id": args.id, "at": now_iso()}
        if kind == "done":
            event["evidence"] = args.evidence
        append_event(event)
        return 0
    records = list(fold(read_events()).values())
    if args.open:
        # Open means not yet shown done by the owner's evidence. An acknowledgment only
        # shows the message arrived.
        records = [r for r in records if not r["done"]]
    for r in records:
        print(f"{r['id']}  to={r['to']}  sent={r['sent'] or '-'}  "
              f"ack={r['acknowledged'] or '-'}  done={r['done'] or '-'}  {r['decision']}")
    return 0


# --------------------------------------------------------------------------- #

def main(argv=None) -> int:
    # Decisions and window names are the user's text and may carry any character; a console
    # whose code page cannot encode one would raise while printing the log. Per-stream and
    # guarded, because a caller redirecting to StringIO has no `reconfigure`.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, TypeError, ValueError, OSError):
            pass
    parser = argparse.ArgumentParser(prog="boss.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("start", help="start the boss session in this tmux tab")
    sub.add_parser("check-start", help="say whether this session was started as the boss")
    sub.add_parser("snapshot", help="record each tab's session, folder and role file")
    hp = sub.add_parser("hangcheck", help="report busy sessions with an unchanged transcript")
    hp.add_argument("--minutes", type=float, default=30)
    lp = sub.add_parser("log", help="the append-only decision log")
    lsub = lp.add_subparsers(dest="log_cmd", required=True)
    la = lsub.add_parser("add")
    la.add_argument("--to", required=True)
    la.add_argument("--decision", required=True)
    for name in ("sent", "ack"):
        lsub.add_parser(name).add_argument("id")
    ld = lsub.add_parser("done")
    ld.add_argument("id")
    ld.add_argument("--evidence", required=True, help="the commit, file or PR state checked")
    lsub.add_parser("show").add_argument("--open", action="store_true")
    args = parser.parse_args(argv)
    if IS_WINDOWS:
        print("boss: needs tmux on Linux or macOS; this is Windows", file=sys.stderr)
        return 2
    if args.cmd == "snapshot" and shutil.which("tmux") is None:
        print("boss: tmux is not installed; the boss works only with tmux", file=sys.stderr)
        return 2
    commands = {"start": cmd_start, "check-start": cmd_check_start, "snapshot": cmd_snapshot,
                "hangcheck": cmd_hangcheck, "log": cmd_log}
    return commands[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
