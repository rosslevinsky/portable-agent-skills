#!/usr/bin/env python3
"""The boss session's scripts: snapshot, hang check and decision log.

Stdlib only, no model calls. Every command reads Claude Code's per-session files in
``~/.claude/sessions/`` and tmux; none of them reads the ``*.key`` files in that folder,
which hold peer tokens. The only glob over that folder is ``*.json``.

One writer per file:

* ``snapshot`` writes ``snapshot.json``. The boss never edits it.
* ``hangcheck`` writes ``hangs.json``. The boss never edits it.
* ``log`` appends to ``decisions.jsonl``. Nothing rewrites that file.
* The state file, ``state.md``, is written by the boss session alone. No command here
  touches it.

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
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Folders, each overridable so a test or a second machine layout can point elsewhere.
HOME = Path.home()


def boss_home() -> Path:
    return Path(os.environ.get("BOSS_HOME") or HOME / ".claude" / "boss")


def sessions_dir() -> Path:
    return Path(os.environ.get("BOSS_SESSIONS_DIR") or HOME / ".claude" / "sessions")


def projects_dir() -> Path:
    return Path(os.environ.get("BOSS_PROJECTS_DIR") or HOME / ".claude" / "projects")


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


def session_alive(session: dict, start_of=None, name_of=None) -> bool:
    """Whether the process that wrote this session record is still that process.

    A record can outlive its process, and after a reboot its pid can belong to another
    program. Where /proc gives a start time, it must equal the record's ``procStart``.
    Without /proc, as on macOS, the process must at least be named ``claude``.
    """
    pid = session.get("pid")
    if not pid_alive(pid):
        return False
    started = (start_of or linux_start_time)(pid)
    if started is None:
        return (name_of or process_name)(pid) == "claude"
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
    # of its two forms, and keep the longest result that names a file.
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
            if rest[n - 1].startswith("-"):
                break
            candidate = absolute(" ".join(rest[:n]))
            if candidate.is_file():
                best = candidate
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
    return {"snapshot": cmd_snapshot, "hangcheck": cmd_hangcheck, "log": cmd_log}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
