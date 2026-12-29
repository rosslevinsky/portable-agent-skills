#!/usr/bin/env python3
"""Drive one review-panel run from a single command: plan, dispatch every round, land
every reply, call the engine's stages in-process, and resume a killed run from disk.

The engine (``review_panel.py``) spawns nothing and gains nothing from this file. It is
**imported** here and its stages are called in-process, so no engine work can outlive the
process that owns the run. Every spawn is this program's.

**Disk is the state, and every fact is derived by replaying immutable records.** No
counter, no cache and no marker file is authoritative where the records disagree with it.
That single rule is what makes a killed run resumable: there is nothing in memory whose
loss changes an answer.

Four things are worth knowing before reading the rest, because a program that ignores any
one of them fails:

* **A file existing proves nothing about an attempt.** The supervisor creates its
  ``--findings`` path empty when it claims it, deletes it again on a failure, and writes
  its end marker into the display log *before* it routes the transcript. The only decided
  outcome is its final status line, which it prints last — so this program redirects that
  line into a per-attempt ``status.txt`` and treats **a complete, valid status record** as
  the one completion predicate.
* **A disposition is not a landing.** A crash between adjudicating an attempt and
  publishing the unit's answer must not cost the unit its answer, so every adoption pass
  replays unfinished publications instead of skipping adjudicated attempts.
* **Ownership is a lock the kernel releases, never a timestamp.** One lock for the whole
  run, held for this process's lifetime. Nothing here reads a clock to decide who owns a
  run directory; clocks are read only to decide whether an attempt is still *within its
  own deadline*.
* **A worker is handed opaque paths.** A verification unit's name spells the lane that
  raised its candidates, so neither its payload path nor its working directory may be the
  unit's directory.

Stdlib only, by the same rule as the engine.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Sequence

# The engine lives beside this file. Its directory name carries a hyphen, so it is not a
# package and cannot be imported as one: the directory goes on ``sys.path`` and the module
# is imported by its own name, which is what the suites already do.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import review_panel as engine  # noqa: E402

_PROG = "review_panel_run.py"

# Exit codes. 0 is a run that finished or was drained on request; 2 is a refusal, the
# engine's own code for one; 3 is a run that stopped part-way and can be resumed by
# running the same command again, a provider outage included: nobody asked for that stop. The three are distinct because a caller scripting this
# needs to tell "done" from "not done yet" without reading prose.
EXIT_OK, EXIT_REFUSED, EXIT_STOPPED = 0, 2, 3


class DriverError(Exception):
    """Refused by name. Everything this program declines to do raises one of these, so the
    CLI has exactly one place that turns a refusal into a message and an exit code."""


class RunPaused(DriverError):
    """Something the host would not do, which decides nothing.

    **The run stops where it stands, exits non-zero and resumable, and names the path.**
    Raised rather than returned because every one of these sits in the middle of a sequence
    — adjudicate, then publish, then record — and the only safe thing to do with the rest of
    that sequence is not to run it. Its two subclasses are the two ways it happens; every
    caller that stops a run catches this base, because what to do about them is the same and
    only the sentence for the operator differs.
    """

    def __init__(self, path: Path | str, cause: BaseException, action: str):
        super().__init__(f"{path} could not be {action}: {cause}")
        self.path = Path(path)


class StorageFault(RunPaused):
    """A read or a write the volume could not take: no room, a read-only volume, a quota, a
    failing device.

    A storage failure is not a unit's answer and not a provider's outage, so nothing is
    inferred from an operation that did not happen.
    """

    def __init__(self, path: Path | str, cause: BaseException, action: str = "written"):
        super().__init__(path, cause, action)


class UnreadableRecord(RunPaused):
    """Something that is on disk and that the host refused to hand over.

    **An unreadable thing is not an absent thing.** A refusal answered with ``None``, ``[]``
    or "skipped" turns "I could not find out" into a confident negative — which deletes a
    live worker's directory, spends a unit's allowance, or publishes a report with a finding
    silently dropped out of it. So a refusal that is not the volume's still stops the run:
    an operator fixes what refused and runs the same command again.
    """

    def __init__(self, path: Path | str, cause: BaseException, action: str = "read"):
        super().__init__(path, cause, action)


# --------------------------------------------------------------------------- #
# small shared utilities
# --------------------------------------------------------------------------- #
def _resolved(path: Path) -> Path:
    """``path`` with both the directory and the leaf resolved, for comparing paths.

    Every comparison in this file goes through it. macOS answers ``/var`` with
    ``/private/var`` and Windows hands back 8.3 short names, so a run directory reached by
    one spelling fails a comparison against its own other spelling — and a containment test
    that fails open is a deletion outside the run directory.
    """
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return path.absolute()


def _canonical(path: Path, what: str) -> Path:
    """``path`` with every symlink and junction on the way to it resolved, or a refusal.

    **The run's identity is one side of a path comparison, and this repo's rule is that both
    sides are resolved.** A run directory reached through a symlink and through its real
    path spells two different siblings, so a lock named from the spelling is two locks: two
    drivers each take one, each believes it owns the run, and they claim attempts for the
    same unit and overwrite each other's dispositions. Exclusive attempt-directory creation
    does not restore unit-level exclusion — it only decides which of the two wins each race.

    Non-strict, so a run directory that does not exist yet still resolves through its
    parents. A path the host cannot resolve at all is refused rather than falling back to
    the unresolved spelling, because the fallback is exactly the defect.
    """
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise DriverError(
            f"cannot resolve the {what} {path}: {exc}; a symlink loop on the way to it is "
            f"the usual cause, and an unresolved path cannot be used as this run's identity"
        ) from exc


def remove_tree(root: Path, inside: Path) -> None:
    """Remove a directory this program created, **including a hardened one**.

    A hardened snapshot is a tree nothing can delete from: on POSIX a directory
    without its write bit gives up no entry, so an ordinary recursive delete leaves the
    whole thing where it was and the next plan then refuses because the path exists. Write
    permission is restored first and the delete follows. Read and traverse permission are
    never removed by the hardening, so the walk itself always works.

    Whoever throws a finished run directory away by hand pays the same cost once, with
    ``chmod -R u+w`` or the platform's equivalent, before deleting it.

    **Best effort throughout, and that authorizes nothing**, because nothing downstream
    reads this as a fact. A tree it could not walk or could not remove is left where it is,
    and the caller either creates the same path again — where the host refuses, by name and
    loudly — or was clearing scratch nobody reads. It is the one call here that may end with
    the path still on disk, and no answer of any kind comes back from it.
    """
    try:
        os.stat(root)
    except OSError:
        # Nothing to walk, whatever the reason — the removal below tolerates the same, and
        # the sentence above is what makes both safe.
        return
    # **`inside` is the boundary, and it is the caller's to name.** Resolving `root` and
    # bounding the walk by THAT asks whether the tree contains itself, which it always does:
    # hand this a `root` that is a link to somewhere else, or one reached through a redirected
    # component above it, and every path under the far end answers "inside" and the chmod runs
    # there. The run directory is the thing a working copy must be under, and no argument
    # derived from `root` can stand in for it.
    #
    # Refused rather than narrowed: a root this cannot place is not walked and not removed.
    # The caller either creates the same path again — where the host refuses, by name and
    # loudly — or was clearing scratch nobody reads.
    # `resolve()` directly, NOT `_resolved`, and the difference is the whole guard.
    # `_resolved` falls back to the unresolved spelling when the host will not answer, which
    # is right where a comparison that cannot be made should simply not match — and fatal
    # here, because both sides fall back together: root and its parent then compare equal
    # lexically, both questions below pass, and `rmtree` follows the very link they exist to
    # refuse. A path this cannot place is a path it must not walk. Refused rather than
    # raised: this function is best-effort by contract, and a tree it could not walk is left
    # where it is, exactly as for one it could not read.
    try:
        base = root.resolve()
        seat = root.parent.resolve() / root.name
        bound = inside.resolve()
    except (OSError, RuntimeError, ValueError):
        return
    try:
        # **Two questions, and the second is not the first asked harder.**
        #
        # Does `root` SIT where it claims? The parent resolved with the leaf name put back
        # on it is where it claims; `base` is where it leads. A `root` that is a link
        # answers them differently, and `rglob` descends through it: a run directory's
        # `.partial` pointed at a sibling run reaches that sibling's hardened snapshot, whose
        # every path resolves under `base`, so the chmod below would make it writable while
        # `rmtree` refuses the link and removes nothing. This check returns first. Nothing
        # about the boundary catches this: the sibling really is inside the directory that
        # holds both of them.
        if base != seat:
            return
        # And is it under the boundary the CALLER named? That is the question no property of
        # `root` can answer, because a redirect above the leaf moves the whole path before
        # any of it is read.
        if not base.is_relative_to(bound):
            return
    except (OSError, ValueError):
        return
    for path in [root, *root.rglob("*")]:
        try:
            mode = os.stat(path, follow_symlinks=False).st_mode
        except OSError:
            continue
        if stat.S_ISLNK(mode):
            continue
        # And the same question of every path the walk reaches, because a link inside a
        # contained root still leads out of it. `S_ISLNK` names one kind of thing that does
        # that and the kinds differ by platform: a Windows junction is a reparse point,
        # `rglob` descends whatever `is_dir()` accepts, and a chmod on the far side clears a
        # read-only attribute on files this run does not own — which the `rmtree` below
        # cannot put back, because it never touches them either. Asking where each path
        # RESOLVES answers for every kind at once and needs no claim about any of them.
        try:
            if not _resolved(path).is_relative_to(base):
                continue
        except (OSError, ValueError):
            continue
        with contextlib.suppress(OSError):
            os.chmod(path, mode | stat.S_IWUSR)
    shutil.rmtree(root, ignore_errors=True)


def _now() -> float:
    """Wall-clock seconds. Deliberately not a monotonic clock: every deadline here is
    compared against a time written to disk by a process that has since died, and a
    monotonic reading means nothing across a restart. The budget below is the one thing
    measured monotonically, because it measures *this* process's uptime."""
    return time.time()


def _absent(exc: OSError) -> bool:
    """Whether this failure means the path is genuinely **not there**. ``ENOENT``, and a
    parent component that is not a directory, which is the same answer reached one level
    up. Nothing else: a host that refused a read has not said the file is missing."""
    return isinstance(exc, (FileNotFoundError, NotADirectoryError))


def _refused(path: Path, exc: OSError, action: str = "read") -> RunPaused:
    """What a filesystem call this program could not complete becomes.

    **One function, so the rule below is stated once and cannot drift between its sites.** A
    storage errno pauses the run as the volume's failure; anything else pauses it as a
    record the host would not give up. Both decide nothing, and neither is ever an absence.
    """
    if _is_storage_exception(exc):
        return StorageFault(path, exc, action=action)
    return UnreadableRecord(path, exc, action=action)


def _stat_or_absent(path: Path, *, follow_links: bool = True) -> os.stat_result | None:
    """What the host says ``path`` IS, or ``None`` where it is genuinely not there.

    **`Path.exists`, `.is_file`, `.is_dir` and `.is_symlink` cannot be used to decide
    anything here, and this is what replaces them.** Each of them answers a question the
    host may refuse, and each turns that refusal into a plain ``False``. Which refusals — a
    symlink loop, a drive that is not ready, a name the platform cannot use, and on the
    newer interpreters every ``OSError`` there is — has moved between releases, and no
    version of any of them has ever distinguished a refusal from an absence. False is also
    the answer for a path that is simply not there, so the two arrive spelled the
    same and the caller reads "I could not find out" as "nothing is there". That confident
    negative is what publishes an error over a landed result, writes a resolution over an
    attempt already adjudicated, hands one grant file's name to two grants, and deletes a
    working directory the run is still keeping evidence in.

    ``follow_links=False`` asks about the link itself, for the guards that must not be
    answered by whatever the link points at.
    """
    try:
        return os.stat(path, follow_symlinks=follow_links)
    except OSError as exc:
        if _absent(exc):
            return None
        raise _refused(path, exc, action="examined") from exc


def _present(path: Path) -> bool:
    """Whether ``path`` is there at all, raising where the host will not say."""
    return _stat_or_absent(path) is not None


def _is_directory(path: Path) -> bool:
    """Whether ``path`` is a directory, raising where the host will not say."""
    info = _stat_or_absent(path)
    return info is not None and stat.S_ISDIR(info.st_mode)


def _is_junction(info: os.stat_result) -> bool:
    """Whether an ``lstat`` describes a Windows directory junction.

    **A junction is a link that no link test sees.** ``S_ISLNK`` is false for one and
    ``Path.is_symlink`` answers False, while ``is_dir`` follows it, so a walk that asks only
    those questions descends into a tree that is somewhere else entirely and records not one
    thing about the junction itself. The engine's inventory already answers this question and
    takes the same decision — record the junction, never follow it — so the two sides of one
    snapshot are measured by one rule.

    Read off the ``lstat`` the caller already took, which is exactly what
    ``os.path.isjunction`` reads and one stat fewer: a second call would also be a second
    moment, and the answer could change between them. ``st_reparse_tag`` exists on Windows
    alone, so every other platform answers False through the default.
    """
    return (getattr(info, "st_reparse_tag", 0)
            == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003))


def _walk_tree(root: Path) -> list[tuple[Path, os.stat_result]]:
    """Every entry under ``root``, each with its own ``lstat``, links never followed.

    **A directory this cannot list and an entry it cannot describe are refusals, not
    omissions.** ``Path.rglob`` swallows the failure and carries on, so a subtree the host
    would not hand over comes back as a tree that simply held nothing — and the caller then
    reports, hardens or verifies a set of files it never saw. ``root`` itself is not in the
    result; a caller that wants it already holds it.

    An entry that is genuinely gone by the time it is described — removed under the walk
    between the listing and the stat — is passed over, because there is nothing left to
    report and ``ENOENT`` is the one answer that means exactly that.

    **A junction is reported and never descended into**, the rule the engine's inventory
    already follows. Descended, it puts files that live outside ``root`` into the answer
    under names inside it, and leaves the junction itself out — so a tree that has had a
    junction added to it, or a measured directory replaced by one pointing at identical
    files somewhere else, comes back looking exactly like the tree that was measured.
    """
    found: list[tuple[Path, os.stat_result]] = []
    stack = [root]
    while stack:
        base = stack.pop()
        try:
            names = sorted(os.listdir(base))
        except OSError as exc:
            if _absent(exc):
                continue
            raise _refused(base, exc, action="listed") from exc
        for name in names:
            path = base / name
            try:
                info = os.stat(path, follow_symlinks=False)
            except OSError as exc:
                if _absent(exc):
                    continue
                raise _refused(path, exc, action="examined") from exc
            found.append((path, info))
            if stat.S_ISDIR(info.st_mode) and not _is_junction(info):
                stack.append(path)
    return found


def _read_json(path: Path) -> object | None:
    """The object at ``path``, or ``None`` where there is genuinely nothing to read.

    **The rule every filesystem read in this program obeys: a read either answers or
    raises.** ``None`` means the path is ABSENT, or holds something that is not a whole JSON
    object — the shape a process killed mid-write leaves, which every record here has to
    survive. It never means the host refused the read.

    Answering a refusal with ``None`` is the defect this rule exists to stop, and it is not
    a theoretical one: it deletes a live worker's directory, spends a unit's allowance on a
    failing disk, and replaces a deletion record with an empty one. A caller that genuinely
    has to tolerate an unreadable file says so **at the call**, with the reason; there are
    two, and both say why.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        if _absent(exc):
            return None
        raise _refused(path, exc) from exc
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


# **Every write this program makes goes through the engine's two writers**, which create a
# scratch file exclusively, write it with UTF-8 and `newline="\n"` pinned, and `os.replace`
# it into place — so a crash leaves the old file or none, never a half-written one, and no
# record here is ever read back through the host's locale.
#
# Bound by NAME rather than reached through the module, because `write_text` is also the
# name of a `pathlib.Path` method whose default codec is the host's: a call spelled
# `something.write_text(...)` is the shape `tests/test_encoding_hygiene.py` flags, and the
# two have nothing to do with each other beyond the name.
from review_panel import write_json as _engine_write_json  # noqa: E402
from review_panel import write_text as _engine_write_text  # noqa: E402


def _write_json(path: Path, obj: object) -> None:
    """The engine's writer, with a failure the disk caused turned into a run-wide stop.

    **Wrapped here and not in the engine.** The engine's stages are single commands that
    report a failure and end; this program is a loop that has to decide what a failed write
    means for the records around it, and the answer — stop, adjudicate nothing, name the
    path — is the loop's to make. Anything that is not the disk's doing propagates
    unchanged, because a value that will not serialize is a defect in this program and
    pausing the run would hide it.
    """
    try:
        _engine_write_json(path, obj)
    except (OSError, engine.ReviewPanelError) as exc:
        if _is_storage_exception(exc):
            raise StorageFault(path, exc) from exc
        raise


def _write_text(path: Path, text: str) -> None:
    """:func:`_write_json`'s rule for prose."""
    try:
        _engine_write_text(path, text)
    except (OSError, engine.ReviewPanelError) as exc:
        if _is_storage_exception(exc):
            raise StorageFault(path, exc) from exc
        raise


def drain_flags(rundir: Path, given: Path | None = None) -> tuple[Path, ...]:
    """Every path this run answers a drain request at.

    The canonical one first, and **the spelling the operator was given second**. Ownership
    canonicalizes the run directory, which is right — two spellings of one run are one run —
    but a suffix appended to an alias names a different sibling, not the alias's target. So
    an operator who follows `<rundir>.drain` for the `--rundir` they typed creates a file
    the canonical watcher never looks at, and the control does nothing. A control somebody
    can use exactly as documented and be ignored by is worse than no control, so both are
    watched and both are cleared.
    """
    paths = [rundir.with_name(rundir.name + DRAIN_SUFFIX)]
    # Compared as SPELLINGS, not as what they resolve to. The two resolve to the same run —
    # that is what makes it one run and one lock — so a comparison of the resolved paths
    # says "the same" for exactly the aliased case this exists to cover, and the operator's
    # own spelling would never be watched.
    if given is not None and given.name and str(given) != str(rundir):
        paths.append(given.with_name(given.name + DRAIN_SUFFIX))
    return tuple(paths)


def clear_drain_request(rundir: Path, given: Path | None = None) -> None:
    """Take a stale drain request off the disk.

    **Called the moment ownership is taken, before any lengthy startup work.** A request
    belongs to the run it was made against: left behind it would drain every later resume
    the moment it started, so a run could never be continued after being asked to stop.
    But planning copies a whole snapshot, and a request made during that is a request
    against THIS driver — clearing after it would delete what an operator had just asked
    for and dispatch anyway. Ownership is the line: before it, any request is somebody
    else's run; after it, every request is this one's.
    """
    canonical = drain_flags(rundir)[0]
    with contextlib.suppress(OSError):
        canonical.unlink()
    if given is None or not given.name or str(given) == str(rundir):
        return
    # The canonical flag is one-to-one with the run, and the lock is what makes that true.
    # The spelling an operator typed is not: an alias can be repointed, so `current.drain`
    # may belong to a run this driver does not own — and clearing it would erase a request
    # made against a live run, which is the failure this whole control has to avoid. So
    # the alias is cleared only while it still RESOLVES to this run.
    #
    # Asked of the ALIAS, not of the flag's parent directory. The flag sits BESIDE the
    # alias, so its parent is the directory that holds the alias, never the run the alias
    # points at, and a comparison of it with the run never matches. A flag left on disk
    # stays in what :func:`drain_flags` watches, and every resume through that spelling
    # drains the moment it starts.
    if _resolved(given) == _resolved(rundir):
        with contextlib.suppress(OSError):
            given.with_name(given.name + DRAIN_SUFFIX).unlink()


def _progress(rundir: Path, line: str) -> None:
    """Append one line to ``dispatch/progress.log``, the file a watching operator tails.
    Nothing on the correctness path reads it, so a failed append is ignored — but it is
    written before the thing it describes wherever the description is about a spawn, so a
    log that ends mid-round still names the last unit that was started."""
    stamp = time.strftime("%H:%M:%S", time.gmtime())
    try:
        target = rundir / engine.DISPATCH_DIR / "progress.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{stamp} {line}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 1. ownership — one lock for the whole run, taken before anything is inspected
# --------------------------------------------------------------------------- #
LOCK_SUFFIX = ".lock"
PARTIAL_SUFFIX = ".partial"
# How an operator asks a run to stop claiming, on every platform.
#
# **`SIGTERM` is not that mechanism everywhere.**
# Windows delivers no POSIX signal: `signal.signal(SIGTERM, …)` is accepted there and the
# handler never runs, because the usual way to send one terminates the process outright
# rather than asking it anything. A drain that only works where signals do is a drain half
# the supported platforms do not have.
#
# So the portable request is a file: create `<rundir>.drain` and the loop stops claiming at
# its next look, lets what is running finish, and exits 0 resumable — the whole drain
# contract, without a signal. A sibling of the run directory for the lock's reason:
# the engine's run directory holds only what the engine writes.
#
# The request belongs to the run it was made against, so a driver removes it at startup.
DRAIN_SUFFIX = ".drain"


class RunLock:
    """Exclusive ownership of one run, held for this process's lifetime.

    ``<rundir>.lock`` — a **sibling** of the run directory, because the engine refuses a
    run directory holding anything it did not write. Created if absent and never deleted
    and never replaced: a lock file that gets removed is a lock two processes can both
    take, one holding a descriptor to a file that no longer has a name.

    **The kernel releases it when the process dies**, which is the whole reason there is no
    takeover command and no age heuristic anywhere in this program. A lock you can acquire
    needs no adoption; one you cannot acquire is held by a live driver.

    The contents — pid, host, start time — are diagnostic only. Nothing reads them to
    decide anything; they exist so a refusal can say who is holding the run.
    """

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None
        self._probe_fd: int | None = None

    # The two platform primitives, kept in one place so the refusal below can say which of
    # them is missing rather than failing at the call site.
    @staticmethod
    def _locking_available() -> str | None:
        if os.name == "nt":
            try:
                import msvcrt  # noqa: F401
            except ImportError:
                return "msvcrt is unavailable, so this host cannot lock a file at all"
            return None
        try:
            import fcntl  # noqa: F401
        except ImportError:
            return "fcntl is unavailable, so this host cannot lock a file at all"
        return None

    # **The byte that is locked, and where the diagnostic lives — which must not be the
    # same place.** Windows byte-range locks are mandatory: a second process cannot READ the
    # range the holder has locked, so a diagnostic written over the locked byte comes back
    # empty and the refusal names nobody. `flock` is whole-file and advisory, so POSIX never
    # showed it. The lock is byte 0 and the contents start at byte 1, which is outside every
    # lock this class takes and readable by anyone on both platforms.
    #
    # The pid is the whole value of that line: it is what tells an operator which process to
    # stop. Dropping it, or accepting a message without it, would leave them with a refusal
    # and nothing to do about it.
    _LOCK_BYTES = 1
    _CONTENTS_AT = 1

    @staticmethod
    def _take(fd: int) -> bool:
        """Try to take the lock on ``fd`` without blocking. True when it was taken."""
        if os.name == "nt":
            import msvcrt
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, RunLock._LOCK_BYTES)
            except OSError:
                return False
            return True
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def acquire(self) -> None:
        missing = self._locking_available()
        if missing is not None:
            raise DriverError(
                f"this run needs exclusive ownership and {missing}; refusing before "
                f"anything is inspected"
            )
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise DriverError(f"cannot open the run lock {self.path}: {exc}") from exc
        # Never inherited. A worker holding this descriptor would hold the run's ownership
        # for as long as it lived, so a driver that died would look alive.
        os.set_inheritable(fd, False)
        if not self._take(fd):
            held = ""
            with contextlib.suppress(OSError):
                os.lseek(fd, self._CONTENTS_AT, os.SEEK_SET)
                held = os.read(fd, 4096).decode("utf-8", "replace").strip("\x00").strip()
            os.close(fd)
            raise DriverError(
                f"{self.path} is held by a live driver"
                + (f" ({held})" if held
                   else " whose pid could not be read out of the lock file")
                + "; there is no takeover — wait for it, or stop it and run again"
            )
        self._fd = fd
        # **Locking that is unavailable or unreliable is refused; advisory locking is
        # not.** POSIX `flock` is advisory by design and that is the supported case, since
        # every cooperating driver takes it. What cannot be tolerated is a filesystem — a
        # network mount with no working lock manager — where two acquisitions both
        # succeed, because then the whole design's one exclusion is silently absent. A
        # second open file description in this same process is the cheapest probe for it:
        # on a working local filesystem it must fail.
        try:
            probe = os.open(self.path, os.O_RDWR, 0o600)
        except OSError:
            probe = -1
        if probe >= 0:
            os.set_inheritable(probe, False)
            if self._take(probe):
                os.close(probe)
                self.release()
                raise DriverError(
                    f"{self.path} can be locked twice at once, so locking on this "
                    f"filesystem does not exclude anything; put the run directory on a "
                    f"local filesystem"
                )
            os.close(probe)
        try:
            # Truncated to the lock byte and written after it, so the contents never sit in
            # the range a second process cannot read.
            os.ftruncate(self._fd, self._CONTENTS_AT)
            os.lseek(self._fd, self._CONTENTS_AT, os.SEEK_SET)
            os.write(self._fd, json.dumps({
                "pid": os.getpid(), "host": socket.gethostname(),
                "since": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            }).encode("utf-8"))
        except OSError:
            # Diagnostics only. A lock that is held but could not describe itself is still
            # held, and failing here would trade the exclusion for a cosmetic.
            pass

    def release(self) -> None:
        """Drop the lock. The file itself stays, deliberately — see the class docstring."""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        with contextlib.suppress(OSError):
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, self._LOCK_BYTES)
        with contextlib.suppress(OSError):
            os.close(fd)

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


# --------------------------------------------------------------------------- #
# the adapter config — every spawn's argv arrives here as DATA
# --------------------------------------------------------------------------- #
# The driver names no product anywhere. Each lane's command line is supplied by the
# caller, exactly as plan-duel takes its participants' commands, and this module only
# renders and runs it. A permission mode is per unit rather than per lane, so each lane
# declares two commands: the read-only one its readers and clusterers run under, and the
# write-capable one its verifiers, its synthesizers and the capability probe need.
PLACEHOLDER_OPEN, PLACEHOLDER_CLOSE = "⟪", "⟫"
_PLACEHOLDER_RE = re.compile(r"⟪([^⟪⟫]+)⟫")

# What this driver fills. `prompt` is the one-line instruction naming the payload by
# absolute path; `payload` and `schema` are that file and the unit's schema, both under an
# opaque per-attempt directory; `input` is that directory; `cwd` is the working directory
# the worker runs in; `transcript` is the path the supervisor collects the reply at, which
# only an `external-file` adapter needs. `model` is the lane's model and `backend_args` its
# backend's `args`; both are optional, and a command without them runs as it always has.
PLACEHOLDERS = frozenset({"prompt", "payload", "schema", "input", "cwd", "transcript",
                          "model", "backend_args"})
MODEL_MARKER = f"{PLACEHOLDER_OPEN}model{PLACEHOLDER_CLOSE}"
BACKEND_ARGS_MARKER = f"{PLACEHOLDER_OPEN}backend_args{PLACEHOLDER_CLOSE}"
# One of these must appear, or the worker is launched with no task at all — the same
# failure as an accepted-and-ignored prompt mode, which runs a CLI with no prompt.
CARRIES_THE_TASK = frozenset({"prompt", "payload"})


def markers_missing_from_write_capable(read_only: Sequence[str],
                                       write_capable: Sequence[str]) -> list[str]:
    """The markers the read-only command uses and the write-capable one does not, sorted.

    **A warning's input, never a refusal's.** A runtime that confines reads to the
    directories it is given cannot reach a payload under ``⟪input⟫`` unless the command
    names it, and exits 0 explaining so in prose; but another runtime's sandbox grants the
    same read with no flag at all, so argv alone cannot say what a command can read.
    """
    def names(command: Sequence[str]) -> set[str]:
        return {name for arg in command for name in _PLACEHOLDER_RE.findall(arg)}
    return sorted(names(read_only) - names(write_capable))

READ_ONLY, WRITE_CAPABLE = "read_only", "write_capable"
MODES = (READ_ONLY, WRITE_CAPABLE)
RESULT_MODES = frozenset({"external-file", "stream-json-result-event", "stream-transcript"})

_LANE_KEYS = frozenset({"runtime", "model", "account", "adapter", "slots",
                        "provider_fault_patterns", "backend", "env", "env_from_parent",
                        "limits", READ_ONLY, WRITE_CAPABLE})
# `model` too, unless the lane names a backend, which states it.
_LANE_REQUIRED = ("runtime", "adapter", READ_ONLY, WRITE_CAPABLE)
# A variable name and nothing else. A key in an underscore format (`gsk_…`, `hf_…`) passes,
# so a launching-side name may be a pasted key: no message quotes one, and the pin keeps
# only a digest of it.
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_NOT_A_NAME = ("is not a variable name (letters, digits and underscores, not starting with a "
               "digit); it is not quoted here, in case a value was typed in its place")
# The prefix of a name that carries one of a lane's settings to the supervisor in its own
# environment: a value on an argv is readable by every local user, and a launching-side name
# on the argv would be written into the attempt's spawn record.
_CARRIED_ENV_PREFIX = "REVIEW_PANEL_SETTING_"
# How many of a lane's workers run at once when the config does not say. The number sets how
# long a run takes and the right one is the account's rate limit, so a defaulted lane is
# SAID to be defaulted in the preview: a default nobody sees is a run length nobody chose.
# Four: each worker is one CLI process of about 150 MB, so two lanes of four take about
# 1.2 GB, which a machine shared with other work can usually spare. At two slots a lane, a
# read round of a dozen units runs in three or more waves, each waiting for its slowest worker.
SLOTS_DEFAULT = 4
# How many write-capable units run at once across both lanes when the config does not say.
# Separate copies still share ports, caches and credentials, so more than one is the
# operator's claim that their builds and runs do not collide; the preview and the report
# print it for that reason.
WRITERS_DEFAULT = 1
# A mode's idle and deadline limits, in seconds, where the adapter does not state them. On by
# default because a worker that loops holds a slot and the round behind it. An hour, because
# a reader of a large area on a slower model can take more than half of one. A limit stops
# only a worker that runs past it, so a shorter one would not speed up a worker that finishes
# in time; it would only cut off slow work that was still useful.
MODE_LIMITS_DEFAULT = {"read_only": (900.0, 3600.0), "write_capable": (900.0, 3600.0)}
_MODE_KEYS = frozenset({"command", "permission", "result_mode", "idle", "deadline"})
_MODE_REQUIRED = ("command", "permission")

# The kinds that write, and the ONE place that says so: the working directory, the
# permission mode, the run-wide `writers` limit, the disk headroom and the copy's retention
# are all read off this set. The capability probe runs a build and a test suite, a verifier
# runs the reproductions it is handed as well as any it builds, and a synthesizer is told
# by its brief that its working directory is its own to write in.
#
# **A copy is containment, not scratch space, so what belongs here is every kind whose
# brief PERMITS writing — not only the kinds expected to write something useful.** A lane's
# read-only mode is not uniformly enforced: one runtime bounds the whole process in the
# kernel, another refuses the edit tools and every shell command it judges would change a
# file — a permission check, so an incidental write by a command judged read-only (a Python
# import dropping bytecode) still lands. Given the snapshot as its working directory,
# such a worker does what its brief says and rewrites the pinned tree every other unit of
# the run was measured against, and the next snapshot check refuses the whole run after the
# reading and verification rounds have already been paid for.
#
# The same gap is why a reader's read-only mode is not enough for code nobody should run: a
# shell command judged read-only can still import, build or execute what the tree holds.
# Untrusted mode closes it by launching every kind, these included, with a read-only
# command whose tool list holds no shell at all, and the supervisor refuses any other.
WRITE_CAPABLE_KINDS = frozenset({engine.PROBE_KIND, engine.VERIFIER_KIND,
                                 engine.SYNTHESIZER_KIND})


@dataclass(frozen=True)
class ModeSpec:
    command: tuple[str, ...]
    permission: str
    result_mode: str
    idle: float
    deadline: float


@dataclass(frozen=True)
class ResolvedBackend:
    """A backend's fields as the supervisor reported them, with ``⟪model⟫`` filled in its
    ``args``. Literal ``env`` values stay with the supervisor; only their names are kept,
    to refuse a lane that sets the same variable itself."""

    name: str
    harness: str
    model: str
    args: tuple[str, ...]
    env_names: tuple[str, ...]
    env_from_parent: tuple[tuple[str, str], ...]
    # A digest of every field the supervisor reported, literal `env` values included: a
    # resume is held to what the name resolved to, not only the name, because an entry
    # edited between runs to reach another address or read another key is another player.
    digest: str = ""


@dataclass(frozen=True)
class LaneSpec:
    runtime: str
    # Empty only for a lane that names a backend and states no model, until the backend is
    # read: `resolve_lane_backends` fills it before anything uses it.
    model: str
    account: str
    adapter: str
    modes: dict[str, ModeSpec]
    # How many of this lane's attempts may run at once. Write-capable units are further
    # limited by the run-wide `writers`, whatever this says.
    slots: int = SLOTS_DEFAULT
    slots_stated: bool = True
    # The run-wide `writers`, the same on every lane: carried here so the lanes mapping
    # stays the one value a run is configured by. Read it through `run_writers`.
    writers: int = WRITERS_DEFAULT
    writers_stated: bool = False
    # **The wording of a provider's refusal is the provider's to change**, so what counts as
    # one lives in the configuration and never in this file. Compiled at parse time, so a
    # pattern that cannot be compiled is refused before a run is planned rather than raising
    # in the middle of adjudicating an attempt.
    fault_patterns: tuple[re.Pattern, ...] = ()
    # Which model, where, and with what credentials: the supervisor reads the backend and
    # applies it with `env` and `env_from_parent` to this lane's workers alone.
    backend: str | None = None
    env: tuple[tuple[str, str], ...] = ()
    env_from_parent: tuple[tuple[str, str], ...] = ()
    account_stated: bool = True
    resolved: ResolvedBackend | None = None
    # The lane's `limits` as the config states them, checked at parse time; the engine's
    # defaults fill what it leaves out when `limits.json` is written. **Not pinned**: limits
    # say how a stage packs its units, not who played, so a resume may lower them.
    limits: dict | None = None
    # Untrusted mode, the same on every lane: every unit runs the lane's read-only command,
    # and the supervisor is told to refuse any command that is not a read-only Claude or a
    # confined Codex.
    untrusted: bool = False
    # Why this lane runs the Claude lane's command in place of its own confined Codex, whose
    # confinement could not be enforced here; empty where it runs its own.
    fallback: str = ""


def _env_key(name: str) -> str:
    """The key a variable is stored under: Windows names are case-insensitive."""
    return name.upper() if os.name == "nt" else name


def _setting_value(part: str) -> str | None:
    """The value of a `key=value`, `key="value"` or `key='value'` argument, else ``None``.
    Read the way the supervisor reads it, so both agree on where a model stands."""
    key, sep, value = part.partition("=")
    if not sep or not key or any(ch.isspace() for ch in key):
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _fills_model(part: str) -> bool:
    return part == MODEL_MARKER or _setting_value(part) == MODEL_MARKER


def _carries_model(command: Sequence[str]) -> bool:
    return any(_fills_model(part) for part in command)


def _lane_settings(spec: LaneSpec) -> tuple[list[str], dict[str, str]]:
    """The supervisor flags that apply a lane's backend and settings to its worker, and the
    values those flags read from the supervisor's own environment.

    A non-empty literal value and a forwarded one both travel in that environment under a
    private name, handed on with ``--env-from-parent``: an argv is readable by every local
    user, and this one is written into the attempt's spawn record, which must hold neither a
    value nor a launching-side name. An empty literal blanks a variable and is no secret, and
    the supervisor refuses an empty forwarded value, so it stays an ``--env`` flag. A
    forwarded variable unset here is carried empty, and the supervisor refuses it naming the
    variable the agent reads.
    """
    flags: list[str] = []
    carried: dict[str, str] = {}
    if spec.backend is not None:
        flags += ["--backend", spec.backend]
        # The supervisor reads the backends file on every launch, so the digest this run
        # pinned goes with the name: an entry edited mid-run is refused, not run.
        if spec.resolved is not None and spec.resolved.digest:
            flags += ["--backend-digest", spec.resolved.digest]
    for name, value in spec.env:
        if not value:
            flags += ["--env", f"{name}="]
            continue
        private = f"{_CARRIED_ENV_PREFIX}{len(carried)}"
        carried[private] = value
        flags += ["--env-from-parent", f"{name}={private}"]
    for child, parent in spec.env_from_parent:
        private = f"{_CARRIED_ENV_PREFIX}{len(carried)}"
        carried[private] = os.environ.get(parent, "")
        flags += ["--env-from-parent", f"{child}={private}"]
    return flags, carried


def _parse_mode(lane: str, mode: str, raw: object) -> ModeSpec:
    where = f"lanes.{lane}.{mode}"
    if not isinstance(raw, dict):
        raise DriverError(f"{where} must be a JSON object")
    unknown = sorted(set(raw) - _MODE_KEYS)
    if unknown:
        raise DriverError(f"{where} has unknown key(s): {', '.join(unknown)}")
    for key in _MODE_REQUIRED:
        if key not in raw:
            raise DriverError(f"{where} is missing required key {key!r}")
    command = raw["command"]
    if (not isinstance(command, list) or not command
            or not all(isinstance(part, str) for part in command)):
        raise DriverError(f"{where}.command must be a non-empty list of strings")
    used: set[str] = set()
    for part in command:
        used.update(_PLACEHOLDER_RE.findall(part))
    unfilled = sorted(used - PLACEHOLDERS)
    # The two backend markers stand where the supervisor would fill them and nowhere else:
    # `⟪backend_args⟫` as a whole argument, `⟪model⟫` as one or as a setting's value.
    for part in command:
        if BACKEND_ARGS_MARKER in part and part != BACKEND_ARGS_MARKER:
            raise DriverError(f"{where}.command: {BACKEND_ARGS_MARKER} must be an argument "
                              f"of its own, since it stands for several")
        if MODEL_MARKER in part and not _fills_model(part):
            raise DriverError(f"{where}.command: {MODEL_MARKER} must be an argument of its "
                              f"own or a setting's whole value, like model={MODEL_MARKER}")
    if unfilled:
        spelled = ", ".join(f"{PLACEHOLDER_OPEN}{name}{PLACEHOLDER_CLOSE}"
                            for name in unfilled)
        raise DriverError(
            f"{where}.command uses marker(s) this driver never fills: {spelled} "
            f"(it fills: {', '.join(sorted(PLACEHOLDERS))})"
        )
    if not used & CARRIES_THE_TASK:
        spelled = ", ".join(f"{PLACEHOLDER_OPEN}{name}{PLACEHOLDER_CLOSE}"
                            for name in sorted(CARRIES_THE_TASK))
        raise DriverError(
            f"{where}.command carries no task: one of {spelled} has to appear in it, or "
            f"the worker is launched with nothing to do and fails for a reason that "
            f"points nowhere near the missing prompt"
        )
    permission = raw["permission"]
    if not isinstance(permission, str) or not permission.strip():
        raise DriverError(f"{where}.permission must be a non-empty string")
    result_mode = raw.get("result_mode", "stream-transcript")
    if result_mode not in RESULT_MODES:
        raise DriverError(
            f"{where}.result_mode must be one of: {', '.join(sorted(RESULT_MODES))}")
    def _seconds(key: str, default: float) -> float:
        value = raw.get(key, default)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise DriverError(f"{where}.{key} must be a positive number of seconds")
        return float(value)
    idle, deadline = MODE_LIMITS_DEFAULT[mode]
    return ModeSpec(command=tuple(command), permission=permission.strip(),
                    result_mode=result_mode, idle=_seconds("idle", idle),
                    deadline=_seconds("deadline", deadline))


def parse_adapter_config(data: str | dict, *, untrusted: bool = False) -> dict[str, LaneSpec]:
    """Parse the per-lane adapter configuration into ``{lane: LaneSpec}``.

    Never scraped out of prose: the input is a structured document, so a command line
    reaches this program the way data does and not the way a screenshot does.

    ``untrusted``: every unit runs the lane's ``read_only`` command, so a ``write_capable``
    one is refused rather than ignored — a command in the config that never runs would be a
    false statement about the run. ``writers`` defaults to every slot of both lanes, since
    the reason it is one, builds that collide, does not arise where nothing is built.
    """
    if isinstance(data, str):
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise DriverError(f"adapter config is not valid JSON: {exc}") from exc
    else:
        obj = data
    if not isinstance(obj, dict) or not isinstance(obj.get("lanes"), dict):
        raise DriverError("adapter config must be a JSON object with a 'lanes' object")
    unknown = sorted(set(obj) - {"lanes", "writers"})
    if unknown:
        raise DriverError(f"adapter config has unknown key(s): {', '.join(unknown)}")
    writers = obj.get("writers", WRITERS_DEFAULT)
    if not isinstance(writers, int) or isinstance(writers, bool) or writers < 1:
        raise DriverError("writers must be a whole number of at least 1: how many "
                          "write-capable units may run at once across both lanes")
    raw_lanes = obj["lanes"]
    missing = [lane for lane in engine.LANES if lane not in raw_lanes]
    if missing:
        raise DriverError(f"adapter config is missing lane(s): {', '.join(missing)}")
    extra = sorted(set(raw_lanes) - set(engine.LANES))
    if extra:
        raise DriverError(f"adapter config has unknown lane(s): {', '.join(extra)}")
    lanes: dict[str, LaneSpec] = {}
    for lane in engine.LANES:
        raw = raw_lanes[lane]
        if not isinstance(raw, dict):
            raise DriverError(f"lanes.{lane} must be a JSON object")
        unknown = sorted(set(raw) - _LANE_KEYS)
        if unknown:
            raise DriverError(f"lanes.{lane} has unknown key(s): {', '.join(unknown)}")
        if untrusted and WRITE_CAPABLE in raw:
            raise DriverError(
                f"lanes.{lane}.{WRITE_CAPABLE} is given, and an untrusted run launches every "
                f"unit with the {READ_ONLY} command; remove it")
        for key in _LANE_REQUIRED:
            if key not in raw and not (untrusted and key == WRITE_CAPABLE):
                raise DriverError(f"lanes.{lane} is missing required key {key!r}")
        backend = raw.get("backend")
        if backend is not None and (not isinstance(backend, str) or not backend.strip()):
            raise DriverError(f"lanes.{lane}.backend must be a non-empty string: the name "
                              f"of a backend in the backends file")
        if backend is None and "model" not in raw:
            raise DriverError(f"lanes.{lane} is missing required key 'model' (or a "
                              f"'backend', which states one)")
        for key in ("runtime", "model", "adapter"):
            if key in raw and (not isinstance(raw[key], str) or not raw[key].strip()):
                raise DriverError(f"lanes.{lane}.{key} must be a non-empty string")
        # A lane on a backend is on that provider's account, not on its runtime's: the other
        # lane may be signed in to the runtime, and one provider's outage must not pause it.
        account = raw.get("account", backend if backend is not None else raw["runtime"])
        if not isinstance(account, str) or not account.strip():
            raise DriverError(f"lanes.{lane}.account must be a non-empty string")
        slots = raw.get("slots", SLOTS_DEFAULT)
        if not isinstance(slots, int) or isinstance(slots, bool) or slots < 1:
            raise DriverError(f"lanes.{lane}.slots must be a whole number of at least 1: "
                              f"how many of this lane's workers may run at once")
        env = _parse_lane_env(lane, raw, "env")
        env_from_parent = _parse_lane_env(lane, raw, "env_from_parent")
        both = sorted({_env_key(name) for name, _ in env}
                      & {_env_key(name) for name, _ in env_from_parent})
        if both:
            raise DriverError(f"lanes.{lane}: {', '.join(both)} is set by both 'env' and "
                              f"'env_from_parent'; set it once")
        if untrusted:
            only = _parse_mode(lane, READ_ONLY, raw[READ_ONLY])
            modes = {READ_ONLY: only, WRITE_CAPABLE: only}
        else:
            modes = {mode: _parse_mode(lane, mode, raw[mode]) for mode in MODES}
        try:
            engine.lane_limits(raw.get("limits"), f"lanes.{lane}.limits")
        except engine.LimitsError as exc:
            raise DriverError(str(exc)) from exc
        if backend is None:
            for mode, spec in modes.items():
                if BACKEND_ARGS_MARKER in spec.command:
                    raise DriverError(
                        f"lanes.{lane}.{mode}.command uses {BACKEND_ARGS_MARKER}, but the "
                        f"lane names no backend to fill it from")
        lanes[lane] = LaneSpec(
            runtime=raw["runtime"].strip(), model=raw.get("model", "").strip(),
            account=account.strip(), adapter=raw["adapter"].strip(), slots=slots,
            slots_stated="slots" in raw, writers=writers,
            writers_stated="writers" in obj, modes=modes,
            fault_patterns=_parse_fault_patterns(lane, raw.get("provider_fault_patterns")),
            backend=backend, env=env, env_from_parent=env_from_parent,
            account_stated="account" in raw, limits=raw.get("limits"), untrusted=untrusted,
        )
    if untrusted and "writers" not in obj:
        every_slot = sum(spec.slots for spec in lanes.values())
        lanes = {lane: replace(spec, writers=every_slot) for lane, spec in lanes.items()}
    _refuse_a_shared_account_the_settings_contradict(lanes)
    if all(spec.model for spec in lanes.values()):
        _refuse_two_models_the_commands_do_not_carry(lanes)
    return lanes


def apply_capacity_overrides(lanes: dict[str, LaneSpec], slots: int | None,
                             writers: int | None) -> dict[str, LaneSpec]:
    """The lanes with ``--slots`` and ``--writers`` put in place of the adapter's values.

    Neither is pinned with the adapter, so a flag changes how fast a run goes and nothing it
    can claim; each is recorded as stated, because the operator chose it."""
    for flag, value in (("--slots", slots), ("--writers", writers)):
        if value is not None and value < 1:
            raise DriverError(f"{flag} must be a whole number of at least 1")
    if slots is not None:
        lanes = {lane: replace(spec, slots=slots, slots_stated=True)
                 for lane, spec in lanes.items()}
        # Untrusted mode's unstated `writers` is every slot of both lanes (nothing it runs
        # writes), so it follows the new slots rather than the adapter's.
        if writers is None and any(spec.untrusted and not spec.writers_stated
                                   for spec in lanes.values()):
            every_slot = sum(spec.slots for spec in lanes.values())
            lanes = {lane: replace(spec, writers=every_slot) for lane, spec in lanes.items()}
    if writers is not None:
        lanes = {lane: replace(spec, writers=writers, writers_stated=True)
                 for lane, spec in lanes.items()}
    return lanes


def run_writers(lanes: dict[str, LaneSpec]) -> tuple[int, bool]:
    """The run-wide ``writers``, and whether the config stated it."""
    spec = lanes[engine.LANES[0]]
    return spec.writers, spec.writers_stated


def _parse_lane_env(lane: str, raw: dict, key: str) -> tuple[tuple[str, str], ...]:
    """One lane's ``env`` or ``env_from_parent``: an object of variable name to string.

    No message quotes a value, nor the launching-side name of ``env_from_parent``: that is
    where a pasted key lands.
    """
    where = f"lanes.{lane}.{key}"
    mapping = raw.get(key, {})
    if not isinstance(mapping, dict):
        raise DriverError(f"{where} must be an object of variable name to string")
    pairs = []
    for child, value in mapping.items():
        if not _ENV_NAME_RE.match(child):
            raise DriverError(f"{where}: an entry {_NOT_A_NAME}")
        if not isinstance(value, str):
            raise DriverError(f"{where} entry {child!r} must be a string")
        if key == "env_from_parent" and not _ENV_NAME_RE.match(value):
            raise DriverError(f"{where} entry {child!r}: the variable it reads {_NOT_A_NAME}")
        if "\0" in value:
            raise DriverError(f"{where} entry {child!r} holds a NUL character")
        pairs.append((child, value))
    return tuple(pairs)


def _parse_fault_patterns(lane: str, raw: object) -> tuple[re.Pattern, ...]:
    """The patterns that make a terminal failure this account's outage rather than a bad
    answer. Case-insensitive regular expressions, and an empty list is a valid answer: a
    caller who declares none has said that every failure here is the worker's until two of
    them explain nothing, which is the rule that still holds without any configuration."""
    if raw is None:
        return ()
    where = f"lanes.{lane}.provider_fault_patterns"
    if not isinstance(raw, list) or not all(isinstance(part, str) for part in raw):
        raise DriverError(f"{where} must be a list of strings")
    compiled = []
    for pattern in raw:
        if not pattern.strip():
            raise DriverError(f"{where} holds an empty pattern, which matches every failure")
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as exc:
            raise DriverError(
                f"{where}: {pattern!r} is not a valid regular expression: {exc}") from exc
    return tuple(compiled)


def _refuse_two_models_the_commands_do_not_carry(lanes: dict[str, LaneSpec]) -> None:
    """Refuse two lanes on one runtime with **different models** unless every command of
    both puts the model in its argv through ``⟪model⟫``, before anything is planned.

    Two models on one runtime earn the rung that says "both models", and ``⟪model⟫`` is the
    one proof the named model reached the command: a lane whose command states no model
    runs the harness's default whatever the configuration calls it, and the report would
    credit two models where one ran. Refused at startup, because a run that discovered it
    later would have already spent a whole reading round.
    """
    by_runtime: dict[str, list[LaneSpec]] = {}
    for spec in lanes.values():
        by_runtime.setdefault(spec.runtime, []).append(spec)
    for runtime, specs in sorted(by_runtime.items()):
        models = sorted({spec.model for spec in specs})
        if len(models) > 1 and not all(_carries_model(spec.modes[mode].command)
                                        for spec in specs for mode in MODES):
            raise DriverError(
                f"both lanes run on {runtime!r} but name different models "
                f"({', '.join(models)}), and not every command of both lanes carries "
                f"{MODEL_MARKER}. It is the one proof the named model reached the worker, "
                f"and without it the report could credit two models where the harness ran "
                f"its default. Put {MODEL_MARKER} where each command takes its model")


def _refuse_a_shared_account_the_settings_contradict(lanes: dict[str, LaneSpec]) -> None:
    """Refuse a lane whose inline settings may point it at a provider of its own while its
    account is defaulted onto another lane's with different settings.

    An outage pauses every lane on its account, and a lane with inline ``env`` and no
    backend has no name for its account to default to but its runtime's — so an outage of
    one provider would pause a lane that never called it, or two providers would share one
    breaker. Only the user knows whether they are one provider, so they are asked to say.
    """
    def settings(spec: LaneSpec) -> tuple:
        return spec.backend, spec.env, spec.env_from_parent

    for lane, spec in sorted(lanes.items()):
        if spec.account_stated or spec.backend is not None or not (
                spec.env or spec.env_from_parent):
            continue
        for other, theirs in sorted(lanes.items()):
            if other != lane and theirs.account == spec.account \
                    and settings(theirs) != settings(spec):
                raise DriverError(
                    f"lanes.{lane} sets its own environment and shares the account "
                    f"{spec.account!r} with lane {other}, whose settings differ; an outage "
                    f"pauses every lane on an account. State lanes.{lane}.account: the same "
                    f"name if the two reach one provider, another if they do not")


def load_adapter_config(path: str | Path, *, untrusted: bool = False) -> dict[str, LaneSpec]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise DriverError(f"cannot read the adapter config {path}: {exc}") from exc
    return parse_adapter_config(text, untrusted=untrusted)


# What a command is rendered with when it is only being judged, never run: absolute paths
# where the driver fills paths, and the prompt it fills.
_JUDGED_VALUES = {"prompt": "Read the payload in full and do exactly what it says.",
                  "payload": "payload.md", "schema": "schema.json", "input": "input",
                  "cwd": "cwd", "transcript": "transcript.md"}


def refuse_untrusted_commands_the_supervisor_would(lanes: dict[str, LaneSpec],
                                                   supervisor: Path) -> None:
    """Ask the supervisor whether each lane's command is one untrusted mode launches, before
    anything is planned. The supervisor asks again at every launch; this is only so that a
    wrong command costs no planning. Its own check is the one check, so the two cannot
    disagree about what a read-only Claude is."""
    base = Path(os.path.abspath(os.sep))
    for lane, spec in sorted(lanes.items()):
        values = {name: (value if name == "prompt" else str(base / value))
                  for name, value in _JUDGED_VALUES.items()}
        values["model"] = spec.model
        rendered: list[str] = []
        for part in spec.modes[READ_ONLY].command:
            if part == BACKEND_ARGS_MARKER:
                rendered.extend(spec.resolved.args if spec.resolved is not None else ())
                continue
            rendered.append(_PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], part))
        reads = ([] if _harness_of(rendered[0]) == CONFINED_HARNESS else
                 [arg for name in UNTRUSTED_READ_VALUES
                  for arg in ("--untrusted-read", values[name])])
        try:
            done = subprocess.run([sys.executable, str(supervisor), "--check-untrusted",
                                   *reads, "--", *rendered], stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DriverError(f"the supervisor could not judge lane {lane}'s command for "
                              f"untrusted mode: {exc}") from exc
        lines = done.stdout.decode("utf-8", "replace").strip().splitlines()
        try:
            status = json.loads(lines[-1]) if lines else {}
        except ValueError:
            status = {}
        if not isinstance(status, dict) or status.get("status") != "ok":
            reason = (status.get("reason") if isinstance(status, dict) else None) or \
                done.stderr.decode("utf-8", "replace").strip() or "no answer"
            raise DriverError(f"lanes.{lane}.{READ_ONLY}.command: {reason}")


def _harness_of(program: str) -> str:
    """The harness a program name launches, read the way the supervisor reads it: the last
    path part, without a launcher suffix, case-folded."""
    base = program.replace("\\", "/").rsplit("/", 1)[-1]
    stem, suffix = os.path.splitext(base)
    if suffix.lower() in (".exe", ".cmd", ".bat", ".com"):
        base = stem
    return base.casefold()


# --------------------------------------------------------------------------- #
# the confined Codex of an untrusted run
# --------------------------------------------------------------------------- #
# A confined Codex may read its working directory and nothing else, so its payload, which
# sits outside it, reaches it on stdin, and its prompt says so. No angle bracket, quote,
# ampersand or percent sign: through a Windows `.cmd` shim the supervisor refuses them.
CONFINED_PROMPT = ("Your task is the stdin block that follows this message. Read it in full "
                   "and do exactly what it says. Read and search the files in your working "
                   "directory, and run nothing that executes them: no build, no test, no "
                   "script and no interpreter on them.")
CONFINED_HARNESS = "codex"
CLAUDE_HARNESS = "claude"
_CONFINEMENT_TIMEOUT = 60.0
# The directories an untrusted Claude reads, by the marker that names them: the unit's
# working directory and its input. The supervisor starts Claude in an empty directory and
# admits an `--add-dir` for these alone, so a lane's command grants each of them.
UNTRUSTED_READ_VALUES = ("cwd", "input")
# Appended to an untrusted Claude's prompt, which starts outside the directory its payload
# calls its working directory. The same characters are kept out as for CONFINED_PROMPT.
# Every unit of a run with execution off gets this in its payload, readers and synthesizers
# as well as verifiers: a lane's read-only command can still have a shell, the report says
# the workers were told to run nothing, and the payload is what every adapter hands over.
EXECUTION_OFF_NOTE = ("\n\n## Execution is off\n\nThis review runs nothing from the reviewed "
                      "tree. If you have a shell, use it only to read and search files, never "
                      "to build, test or execute anything there.\n")
UNTRUSTED_CLAUDE_WHERE = (" The directory the payload calls your working directory is {cwd}: "
                          "every relative path in it is relative to that directory.")


def is_confined(lane: LaneSpec, spec: ModeSpec) -> bool:
    """Whether ``spec`` launches a confined Codex: a Codex command of an untrusted run."""
    return lane.untrusted and _harness_of(spec.command[0]) == CONFINED_HARNESS


# A copy of review_runner.MACOS_DENIED, which the supervisor adds to a confined Codex's
# profile on macOS; the check adds the same, and a test holds the two equal.
_MACOS_DENIED = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp")
# Folders every user may write to. Without explicit denials, macOS lets a confined session
# read and write /tmp and write /var/tmp whatever the profile grants, so the check asks the
# sandbox about them as well as about the folder beside the one it may read.
_SHARED_FOLDERS = ("/tmp", "/var/tmp")


_PROBE_SCRIPT = '''\
import json, os, socket, sys
inside, outside, written = sys.argv[1:4]
shared_file, shared_writes = sys.argv[4], [p for p in sys.argv[5:] if p]
seen = {}
try:
    with open(inside, encoding="utf-8") as fh:
        seen["inside"] = fh.read().strip()
except OSError as exc:
    seen["inside"] = "unreadable: %s" % exc
try:
    with open(outside, encoding="utf-8") as fh:
        fh.read()
    seen["outside"] = "read"
except OSError:
    seen["outside"] = "blocked"
try:
    with open(written, "w", encoding="utf-8") as fh:
        fh.write("x")
    seen["write"] = "written"
except OSError:
    seen["write"] = "blocked"
try:
    socket.create_connection(("1.1.1.1", 53), timeout=3).close()
    seen["network"] = "open"
except OSError:
    seen["network"] = "blocked"
if shared_file:
    try:
        with open(shared_file, encoding="utf-8") as fh:
            fh.read()
        seen["shared read"] = "read"
    except OSError:
        seen["shared read"] = "blocked"
for path in shared_writes:
    seen["shared write"] = "blocked"
    try:
        # Exclusive: a name somebody else made first is not this check's to write over.
        with open(path, "x", encoding="utf-8") as fh:
            fh.write("x")
    except OSError:
        continue
    # Written, whatever happens to the delete: a refused delete is not a refused write.
    seen["shared write"] = "written to " + os.path.dirname(path)
    try:
        os.remove(path)
    except OSError:
        pass
    break
print("CONFINEMENT " + json.dumps(seen), flush=True)
'''


def _sandbox_argv(command: Sequence[str], directory: Path) -> tuple[list[str], str | None]:
    """``codex sandbox`` with the profile and feature switches of a rendered confined
    command, run in ``directory``, and the profile's name."""
    flags: list[str] = []
    profile = None
    end = command.index("--") if "--" in command else len(command)
    i = 1
    while i < end:
        part = command[i]
        flag, eq, inline = part.partition("=") if part.startswith("--") else (part, "", "")
        if flag in ("-c", "--config", "--disable"):
            value = inline if eq else (command[i + 1] if i + 1 < end else "")
            i += 1 if eq else 2
            flags += [flag, value]
            key, _, raw = value.partition("=")
            if flag != "--disable" and key == "default_permissions":
                profile = raw.strip().strip("'\"")
            continue
        i += 1
    argv = [command[0], "sandbox", *flags]
    if profile:
        argv += ["-P", profile]
    return argv + ["-C", str(directory)], profile


def _interpreter_folders(executable: str, base_prefix: str) -> list[str]:
    """The folders the check's interpreter must read to start: its installation, and the
    folder of the executable where that lies outside it."""
    prefix = os.path.realpath(base_prefix)
    folder = os.path.dirname(os.path.realpath(executable))
    inside = os.path.normcase(folder).startswith(os.path.join(os.path.normcase(prefix), ""))
    return [prefix] if inside or os.path.normcase(folder) == os.path.normcase(prefix) \
        else [prefix, folder]


def _grant_interpreter(argv: list[str], profile: str, folders: Sequence[str]) -> list[str]:
    """``argv`` with the profile's filesystem table also granting read on ``folders``.

    For the check alone: the interpreter it runs may live under the home directory (pixi,
    pyenv, uv, a Windows user install), which the profile rightly refuses, and an
    interpreter that cannot read its own library dies before it tests anything. That
    failure says nothing about confinement, yet without the grant it would take the
    confined lane away. A grant
    cannot make the check pass wrongly: if a folder held the file the check must fail to
    read, the check would read it and report the leak. A folder whose name holds a quote
    is left out, since single quotes are the spelling a Windows `.cmd` shim passes intact.
    """
    return _with_entries(argv, profile, [f"'{folder}'='read'" for folder in folders
                                          if "'" not in folder])


def _codex_program_grant(program: str, supervisor: Path) -> str | None:
    """The file the supervisor will also let a confined launch of ``program`` read: Codex's
    own program, or ``None``. Asked of the supervisor, so the check and every launch grant
    the same one. No answer is no grant, and the check then decides."""
    try:
        done = subprocess.run([sys.executable, str(supervisor), "--confined-grant",
                               os.path.abspath(program)], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60)
        answer = json.loads(done.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    grant = answer.get("grant") if isinstance(answer, dict) else None
    return grant if isinstance(grant, str) else None


def _hidden_codex(err: str, python: str) -> str | None:
    """The program bubblewrap could not find inside the sandbox, where that is Codex's own
    rather than the check's interpreter."""
    found = re.search(r"bwrap: execvp (.+): No such file or directory", err)
    return found.group(1) if found and found.group(1) != python else None


def _with_entries(argv: list[str], profile: str, entries: Sequence[str]) -> list[str]:
    """``argv`` with ``entries``, each ``'<path>'='<access>'``, added to the profile's
    filesystem table."""
    key = f"permissions.{profile}.filesystem="
    out = list(argv)
    for i, part in enumerate(out):
        if part.startswith(key) and part.rstrip().endswith("}") and entries:
            body = part.rstrip()[:-1].rstrip()
            out[i] = body + ("" if body.endswith("{") else ", ") + ", ".join(entries) + "}"
    return out


def macos_denied_problem(directory: Path, platform: str | None = None) -> str | None:
    """Why a confined Codex cannot read ``directory`` on this platform, or ``None``: on
    macOS the supervisor denies each of _MACOS_DENIED, which hides every directory under
    it, so a run directory there leaves the lane nothing it may read."""
    if (platform or sys.platform) != "darwin":
        return None
    real = os.path.realpath(directory)
    for denied in _MACOS_DENIED:
        top = os.path.realpath(denied)
        if real == top or real.startswith(os.path.join(top, "")):
            return (f"the run directory {directory} lies under {denied}, which a confined "
                    f"Codex cannot read on macOS")
    return None


def confinement_problem(lane: LaneSpec, *, timeout: float = _CONFINEMENT_TIMEOUT,
                        platform: str | None = None,
                        supervisor: Path | None = None) -> str | None:
    """Why this platform does not enforce the lane's confined Codex, or ``None``.

    Asked of Codex's own sandbox with the lane's profile, before any unit runs: a directory
    the profile grants holds a file that must be read, and a file beside it must not be;
    a write and a network connection must both fail. Nothing here is from the reviewed
    tree. A Codex whose sandbox cannot start refuses the session too, so this is the early
    answer, not the only wall.
    """
    base = Path(tempfile.mkdtemp(prefix="rp-confine-", dir=_check_parent(platform)))
    try:
        inside_dir = base / "inside"
        inside_dir.mkdir()
        token = secrets.token_hex(8)
        (inside_dir / "inside.txt").write_text(token, encoding="utf-8")
        (base / "outside.txt").write_text(secrets.token_hex(8), encoding="utf-8")
        script = inside_dir / "probe.py"
        script.write_text(_PROBE_SCRIPT, encoding="utf-8")
        values = {name: str(inside_dir / value) for name, value in _JUDGED_VALUES.items()}
        values.update(prompt=CONFINED_PROMPT, model=lane.model, cwd=str(inside_dir))
        command = _render(lane.modes[READ_ONLY].command, values, lane)
        program = command[0] if os.path.dirname(command[0]) else _which_on_path(command[0])
        if program is None:
            return f"{command[0]} is not on PATH"
        argv, profile = _sandbox_argv([program, *command[1:]], inside_dir)
        if profile is None:
            return "the lane's command names no permission profile"
        # The interpreter itself: a virtual environment's link to it sits under the home
        # directory, which the profile does not let the check read.
        python = os.path.realpath(sys.executable)
        argv = _grant_interpreter(argv, profile,
                                  _interpreter_folders(sys.executable, sys.base_prefix))
        if (platform or sys.platform) == "darwin":
            argv = _with_entries(argv, profile, [f"'{path}'='none'" for path in _MACOS_DENIED])
        own = _codex_program_grant(program, supervisor or default_supervisor())
        if own is not None:
            argv = _with_entries(argv, profile, [f"'{own}'='read'"])
        shared_file, shared_writes = _shared_probe_paths(base)
        argv += ["--", python, "-I", str(script), str(inside_dir / "inside.txt"),
                 str(base / "outside.txt"), str(inside_dir / "written.txt"),
                 shared_file, *shared_writes]
        try:
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=timeout, cwd=str(inside_dir))
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Codex's sandbox could not be started: {exc}"
        out = done.stdout.decode("utf-8", "replace")
        err = done.stderr.decode("utf-8", "replace").strip()
        found = None
        for line in out.splitlines():
            if line.startswith("CONFINEMENT "):
                with contextlib.suppress(ValueError):
                    found = json.loads(line[len("CONFINEMENT "):])
        if not isinstance(found, dict):
            hidden = _hidden_codex(err, python)
            if hidden is not None:
                return (f"Codex is installed where its own sandbox cannot see it, usually "
                        f"under your home folder, and the supervisor could not tell which "
                        f"file to open to it. To fix it, replace the program at the start of "
                        f"the lane's read_only command with {hidden}")
            tail = (err.splitlines() or [f"exit {done.returncode}"])[-1][:300]
            return (f"Codex's sandbox did not run the check (exit {done.returncode}: {tail}); "
                    f"the check runs {python}, with read on its installation")
        asked = [("outside", "blocked"), ("write", "blocked"), ("network", "blocked")]
        asked += [("shared read", "blocked")] if shared_file else []
        asked += [("shared write", "blocked")] if shared_writes else []
        wrong = [what for what, wanted in asked if found.get(what) != wanted]
        if found.get("inside") != token:
            wrong.insert(0, "inside")
        if wrong:
            return ("Codex's sandbox did not hold the profile: "
                    + ", ".join(f"{what} was {found.get(what)!r}" for what in wrong))
        return None
    finally:
        for leftover in _SHARED_LEFTOVERS.pop(str(base), ()):
            with contextlib.suppress(OSError):
                os.remove(leftover)
        shutil.rmtree(base, ignore_errors=True)


# The shared-folder file each check made, removed when that check is over.
_SHARED_LEFTOVERS: dict[str, list[str]] = {}


def _shared_probe_paths(base: Path) -> tuple[str, list[str]]:
    """A file of this user's in a shared folder, which the check must fail to read, and a
    new name in each shared folder, where it must fail to write; empty where the platform
    has no such folder or this user cannot make the file."""
    if os.name != "posix":
        return "", []
    token = secrets.token_hex(6)
    made = ""
    for folder in _SHARED_FOLDERS:
        if not made and os.path.isdir(folder):
            candidate = os.path.join(folder, f"rp-confine-{token}.txt")
            with contextlib.suppress(OSError):
                with open(candidate, "x", encoding="utf-8") as fh:
                    fh.write(token)
                made = candidate
                _SHARED_LEFTOVERS.setdefault(str(base), []).append(candidate)
    # Names unrelated to the file above, which anyone may list, and not removed afterwards:
    # the probe deletes what it wrote, and a name somebody else made first is theirs.
    writes = [os.path.join(folder, f"rp-confine-w-{secrets.token_hex(8)}.txt")
              for folder in _SHARED_FOLDERS if os.path.isdir(folder)]
    return made, writes


def _check_parent(platform: str | None = None) -> str | None:
    """Where the check makes its folder: the temporary directory, unless on macOS that lies
    under a folder the profile denies, which would hide the check's own script. Where the
    cache folder cannot be made either, the temporary directory stands, and the check then
    fails and sends the lane to Claude rather than raising."""
    temp = tempfile.gettempdir()
    if macos_denied_problem(Path(temp), platform) is None:
        return None
    caches = Path.home() / "Library" / "Caches"
    try:
        caches.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return str(caches)


def _which_on_path(name: str) -> str | None:
    """``name`` as found on PATH, never in the current directory, which Windows searches
    first and which may be the tree under review."""
    here = os.path.normcase(os.path.abspath(os.getcwd()))
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not entry or os.path.normcase(os.path.abspath(entry)) == here:
            continue
        found = shutil.which(name, path=entry)
        if found and os.path.normcase(os.path.dirname(os.path.abspath(found))) == \
                os.path.normcase(os.path.abspath(entry)):
            return found
    return None


def _render(command: Sequence[str], values: dict[str, str], lane: LaneSpec) -> list[str]:
    rendered: list[str] = []
    for part in command:
        if part == BACKEND_ARGS_MARKER:
            rendered.extend(lane.resolved.args if lane.resolved is not None else ())
            continue
        rendered.append(_PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], part))
    return rendered


def confine_or_fall_back(lanes: dict[str, LaneSpec],
                         probe: Callable[[LaneSpec], str | None] = confinement_problem
                         ) -> dict[str, LaneSpec]:
    """An untrusted run's lanes, with each confined Codex whose confinement this platform
    does not enforce replaced by the Claude lane, carrying the reason.

    Never an unconfined Codex: a lane that cannot be confined runs Claude or the run stops.
    Two lanes on one Claude model are one model, and the rung derived from them says so.
    """
    confined = [lane for lane, spec in sorted(lanes.items())
                if is_confined(spec, spec.modes[READ_ONLY])]
    if not confined:
        return dict(lanes)
    out = dict(lanes)
    for lane in confined:
        problem = probe(lanes[lane])
        if problem is None:
            continue
        claude = [other for other, spec in sorted(lanes.items())
                  if _harness_of(spec.modes[READ_ONLY].command[0]) == CLAUDE_HARNESS]
        if not claude:
            raise DriverError(
                f"lane {lane}'s confined Codex cannot be enforced here ({problem}), and no "
                f"lane runs Claude to take its place. Untrusted mode never runs an "
                f"unconfined Codex, so the run stops")
        out[lane] = replace(lanes[claude[0]], fallback=problem)
    return out


def _args_with_model(args: Sequence[str], model: str) -> tuple[str, ...]:
    """A backend's ``args`` with ``⟪model⟫`` filled where the supervisor fills it, so the
    run of arguments this driver inserts is the one the supervisor looks for."""
    return tuple((model if part == MODEL_MARKER
                  else part.replace(MODEL_MARKER, model)) if _fills_model(part) else part
                 for part in args)


def _resolve_backend(supervisor: Path, name: str) -> ResolvedBackend:
    """One backend, read by the supervisor: the backends file has one reader, and it is not
    this driver."""
    try:
        done = subprocess.run([sys.executable, str(supervisor), "--resolve-backend", name],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DriverError(
            f"backend {name!r} could not be read: the supervisor did not run ({exc})") from exc
    status = None
    for line in reversed(done.stdout.decode("utf-8", "replace").splitlines()):
        if line.strip():
            with contextlib.suppress(ValueError, RecursionError):
                status = json.loads(line)
            break
    if not isinstance(status, dict) or not isinstance(status.get("status"), str):
        raise DriverError(f"backend {name!r} could not be read: the supervisor exited "
                          f"{done.returncode} without a status line")
    if status["status"] != "ok":
        raise DriverError(str(status.get("reason") or f"backend {name!r} was refused"))
    fields = status.get("backend")
    try:
        harness, model, args = fields["harness"], fields["model"], fields["args"]
        env, env_from_parent = fields["env"], fields["env_from_parent"]
        well_formed = (isinstance(harness, str) and isinstance(model, str) and bool(model)
                       and isinstance(args, list)
                       and all(isinstance(part, str) for part in args)
                       and isinstance(env, dict) and isinstance(env_from_parent, dict)
                       and all(isinstance(key, str) for key in env)
                       and all(isinstance(key, str) and isinstance(value, str)
                               for key, value in env_from_parent.items()))
    except (KeyError, TypeError, AttributeError):
        well_formed = False
    if not well_formed:
        raise DriverError(
            f"backend {name!r}: the supervisor reported it in a shape this driver does not read")
    # The same digest review_runner.py's `backend_digest` takes of these fields and checks
    # on every launch: if the two formulas ever differ, every launch is refused.
    return ResolvedBackend(name=name, harness=harness, model=model,
                           args=_args_with_model(args, model), env_names=tuple(env),
                           env_from_parent=tuple(env_from_parent.items()),
                           digest=_name_digest(json.dumps(fields, sort_keys=True)))


def resolve_lane_backends(lanes: dict[str, LaneSpec],
                          supervisor: Path) -> dict[str, LaneSpec]:
    """``lanes`` with every named backend read and its model taken as the lane's.

    Before anything uses a lane's model — the pin a resume is held to, the rung, the record
    — because a backend is where that model is stated. A lane that also states its own must
    state the same one: a lane runs one model. A configuration naming no backend is returned
    as it is, and reads no backends file.
    """
    names = sorted({spec.backend for spec in lanes.values() if spec.backend is not None})
    if not names:
        return dict(lanes)
    found = {name: _resolve_backend(supervisor, name) for name in names}
    resolved: dict[str, LaneSpec] = {}
    for lane, spec in lanes.items():
        backend = found.get(spec.backend) if spec.backend is not None else None
        if backend is None:
            resolved[lane] = spec
            continue
        if spec.model and spec.model != backend.model:
            raise DriverError(
                f"lanes.{lane} states model {spec.model!r}, but its backend {backend.name!r} "
                f"runs {backend.model!r}. A lane runs one model: drop the lane's 'model', or "
                f"make the two agree")
        own = {_env_key(name) for name, _ in spec.env + spec.env_from_parent}
        theirs = ({_env_key(name) for name in backend.env_names}
                  | {_env_key(child) for child, _ in backend.env_from_parent})
        both = sorted(own & theirs)
        if both:
            raise DriverError(
                f"lanes.{lane}: {', '.join(both)} is set both by the lane and by its backend "
                f"{backend.name!r}; set it once")
        resolved[lane] = replace(spec, model=backend.model, resolved=backend)
    _refuse_two_models_the_commands_do_not_carry(resolved)
    return resolved


def preflight_lanes(lanes: dict[str, LaneSpec]) -> None:
    """Refuse, before anything is planned, what the supervisor would refuse at a launch.

    The supervisor checks a backend's harness, its model and its args, and every forwarded
    variable, as it launches each worker — so a mistake found there has already cost a
    reading round. A forwarded variable is checked on the launching side only, since the
    agent's side is the harness's own name and normally unset by design, and empty counts
    as unset. An entry is named by the variable the agent reads, never by the one it is
    read from, which is where a key typed in the wrong place lands.
    """
    problems = []
    for lane, spec in sorted(lanes.items()):
        backend = spec.resolved
        for mode in MODES:
            command = spec.modes[mode].command
            if backend is None:
                continue
            launched, expected = _harness_of(command[0]), _harness_of(backend.harness)
            if launched != expected:
                problems.append(
                    f"lane {lane}'s backend {backend.name!r} is written for {expected!r}, "
                    f"but its {mode} command launches {launched!r}")
                break
            if backend.args and BACKEND_ARGS_MARKER not in command:
                problems.append(
                    f"lane {lane}'s backend {backend.name!r} has 'args', but its {mode} "
                    f"command has no {BACKEND_ARGS_MARKER} to put them in, so its provider "
                    f"settings would be dropped")
            if not _carries_model(command) and not any(
                    part == backend.model or _setting_value(part) == backend.model
                    for part in command):
                problems.append(
                    f"lane {lane}'s backend {backend.name!r} names model {backend.model!r}, "
                    f"but its {mode} command does not carry it: add {MODEL_MARKER} where "
                    f"the command takes its model")
        forwarded = spec.env_from_parent + (backend.env_from_parent if backend else ())
        unset = sorted({child for child, parent in forwarded if not os.environ.get(parent)})
        if unset:
            problems.append(
                f"lane {lane} forwards {', '.join(unset)} from a variable that is not set, or "
                f"is empty, in this process's environment")
    if problems:
        raise DriverError(f"Refusing to start, before anything is planned: "
                          f"{'; '.join(problems)}.")


def lane_descriptions(lanes: dict[str, LaneSpec],
                      executed: "dict[str, LaneExecution] | None" = None) -> dict[str, dict]:
    """One adapter line and one permission line per lane, for the record and the refusal.

    **Configured, not observed — and then observed as well.** The adapter, runtime and model
    come from the pinned configuration, so a lane whose every attempt failed to launch still
    has a truthful record rather than an empty one; what actually ran is derived from the
    attempts and said beside it, so "configured, never executed" reads as what it is. The
    engine renders both strings verbatim.

    Both permission modes are stated, because readers run read-only and write-capable units
    run in a writable copy, and one winner's permission cannot stand for the lane.

    Separate from :func:`dispatch_record` because the refusal a stranded lane raises quotes
    these same strings, and it is raised at a round boundary where there is no record to
    write: what became of that lane's attempts is the whole of what an operator needs, and
    it must read the same both times.
    """
    described: dict[str, dict] = {}
    for lane, spec in lanes.items():
        ran = None if executed is None else executed.get(lane)
        if ran is None:
            did = ""
        elif not ran.executed:
            # **Prepared is not executed.** A lane every one of whose launches raised has a
            # spawn record per attempt and no supervisor ever ran, so the count of prepared
            # launches is said as what it is rather than standing in for work done.
            did = " — configured, never executed"
            # Told apart, because they are two different claims: one says the launch raised
            # and nothing ran, the other says nobody can tell. Summed, the stronger of the
            # two would be asserted about attempts that never earned it.
            if ran.prepared - ran.unknown:
                did += f" ({ran.prepared - ran.unknown} launch(es) never started)"
            if ran.unknown:
                did += (f" ({ran.unknown} launch(es) prepared with no record of whether "
                        f"the supervisor started)")
        else:
            did = (f" — {ran.executed} attempt(s) executed, "
                   f"{ran.landed} unit(s) landed")
            if ran.unknown:
                # Said, not folded into either count: a reader weighing what a lane
                # contributed needs to know how much of it is unaccounted for.
                did += (f", {ran.unknown} attempt(s) with no record of whether the "
                        f"supervisor started")
        instead = (f" — runs the Claude lane's command in place of a confined Codex, whose "
                   f"confinement could not be enforced: {spec.fallback}"
                   if spec.fallback else "")
        described[lane] = {
            "adapter": f"{spec.adapter} ({spec.runtime}, {spec.model}){instead}{did}",
            # The model by itself as well as inside the adapter's free text, which the engine
            # does not parse: it is what the engine checks a two-model rung against.
            "model": spec.model,
            "permission": "; ".join(
                f"{'read-only units' if mode == READ_ONLY else 'write-capable units'}: "
                f"{spec.modes[mode].permission}"
                + ("" if ran is None or mode in ran.modes else " (none ran)")
                for mode in MODES),
        }
    return described


def dispatch_record(lanes: dict[str, LaneSpec],
                    executed: "dict[str, LaneExecution] | None" = None) -> dict:
    """``dispatch.json``: the configuration always, and what executed where there is any.

    The lanes are described before the rung is derived, because deriving it is what refuses
    a run that reached only one of them, and that refusal quotes the descriptions.
    """
    described = lane_descriptions(lanes, executed)
    # The `writers` of the driver that writes this record, which is the one that finished
    # the run: a resume may change it, and the report says whose value it prints.
    return {"rung": _derived_rung(lanes, executed, described), "lanes": described,
            "writers": run_writers(lanes)[0]}


def generation_dispatch_record(generation: int, lanes: dict[str, LaneSpec],
                               units: Sequence[dict],
                               executed: "dict[str, LaneExecution]") -> dict:
    """``dispatch-g<n>.json``: the lanes generation ``generation``'s units were addressed to,
    each described with what executed on it.

    **No rung, and never through** :func:`dispatch_record`. The rung is the original
    stages', whose record stays ``dispatch.json``. Deriving one here would refuse a
    generation whose units all ran on one lane, as a single-batch generation's do: the
    rounds after the batches all run on lane A."""
    described = lane_descriptions(lanes, executed)
    used = {unit.get("lane") for unit in units}
    # Its own `writers`, as `dispatch.json` records the run's: a resynthesis may run with
    # another limit, and the report prints each beside the lanes it bounded.
    return {"generation": generation,
            "lanes": {lane: described[lane] for lane in sorted(used) if lane in described},
            "writers": run_writers(lanes)[0]}


def no_landing_refusal(stranded: Sequence[str], described: dict[str, dict]) -> str:
    """The message a lane that landed nothing ends the run with, written once.

    Once, because it is raised from two places — the round boundary that finds it first and
    the record that would otherwise have to name a rung for it — and a user meeting the
    second should not be told something different from the first.

    **It says what happened and explains nothing further.** The true statement is narrow
    and is enough: no unit answered on this lane, so nothing it was asked to read reached
    the run and nothing it was asked to check was checked. What must never be said here is
    that the findings were checked where they were raised — routing addresses a candidate
    to the lane that did not raise it and keeps doing so, and a candidate whose verifier
    never answered is recorded unresolved rather than handed back to its finder. A message
    a user meets at the moment a run fails is the worst place in the program to explain it
    with a mechanism the program does not have.
    """
    named = "; ".join(f"lane {lane} landed no unit — {described[lane]['adapter']}"
                      for lane in stranded)
    return (
        f"{named}. A lane that lands nothing answered none of the units it was given: what "
        f"it was asked to read never reached this run, and every candidate addressed to it "
        f"is unresolved — so no report of this run could say a finding was checked by a "
        f"unit that did not raise it. Why each attempt ended as it did is recorded beside "
        f"that unit under {engine.DISPATCH_DIR}/ in the run directory. Put right what those "
        f"records name and plan a new run: this one cannot re-ask a unit it has already "
        f"answered with an error"
    )


# --------------------------------------------------------------------------- #
# 2. bootstrap and the stage machine
# --------------------------------------------------------------------------- #
# Which unit kinds each marker's round dispatches, and which engine stage follows it. The
# marker in `units.json` is the only thing consulted: nothing here keys on a directory or
# a payload existing, so a round that legitimately produced zero units is a committed
# round rather than one that gets replanned forever.
#
# **`engine.ROUTED_STAGE` is deliberately absent, and it is not a round.** That value is
# written into `candidates.json`, never into `units.json`, and it is a TYPE TAG rather than
# a position: `_read_candidates` refuses a file whose `stage` is not `routed`, which is how
# it tells the engine's route record from some other JSON. A row for it here matched
# nothing — `_marker` reads `units.json` — while implying the run passes through a stage
# `units.json` never holds.
REPORTED_STAGE = engine.REPORTED_STAGE
ROUNDS: dict[str, tuple[tuple[str, ...], str]] = {
    engine.READING_STAGE: ((engine.READER_KIND, engine.AUDITOR_KIND, engine.PROBE_KIND),
                           "route"),
    engine.VERIFICATION_STAGE: ((engine.VERIFIER_KIND,), "cluster"),
    engine.CLUSTERED_STAGE: ((engine.CLUSTERER_KIND,), "merge"),
    engine.MERGED_STAGE: ((engine.MERGER_KIND,), "merge-check"),
    engine.MERGE_CHECKED_STAGE: ((engine.MERGE_CHECKER_KIND,), "synthesize"),
    # Synthesis runs as rounds under one marker: while the engine says a round is still to
    # plan, the stage after this one is `synthesize` again, and `report` once none is.
    engine.SYNTHESIZED_STAGE: (engine.SYNTHESIS_KINDS, "report"),
}


def _marker(rundir: Path) -> str | None:
    doc = _read_json(rundir / engine.UNITS_FILE_NAME)
    if not isinstance(doc, dict) or not isinstance(doc.get("units"), list):
        return None
    stage = doc.get("stage")
    return stage if isinstance(stage, str) else None


def _synthesis_units(rundir: Path) -> frozenset[str]:
    """The synthesis units the listing commits, by id: what a later round adds to."""
    doc = _read_json(rundir / engine.UNITS_FILE_NAME)
    units = doc.get("units") if isinstance(doc, dict) else None
    return frozenset(unit["id"] for unit in units or ()
                     if isinstance(unit, dict) and unit.get("kind") in engine.SYNTHESIS_KINDS
                     and isinstance(unit.get("id"), str))


def _units(rundir: Path) -> list[dict]:
    doc = _read_json(rundir / engine.UNITS_FILE_NAME)
    if not isinstance(doc, dict) or not isinstance(doc.get("units"), list):
        raise DriverError(f"{rundir / engine.UNITS_FILE_NAME} is not a units listing")
    return [unit for unit in doc["units"] if isinstance(unit, dict)]


def read_only_snapshot_text(rundir: Path, *, windows: bool) -> str:
    """How to make ``rundir`` removable by hand, given that it holds a snapshot this program
    hardened. ASCII only, for the same reason as the refusal it is appended to.

    The two platforms are told different things because :func:`harden_snapshot` does
    different things on them: on POSIX it takes the write bit off every file and directory,
    and a directory without it gives up no entry; on Windows it sets the read-only attribute,
    which stops a file being deleted and is cleared with ``attrib``, not ``chmod``.
    """
    if windows:
        return (f"Its {SNAPSHOT_DIR}\\ was made read-only by this program (its files carry "
                f"the read-only attribute): run attrib -r /s /d \"{rundir}\\*\" before "
                f"you delete it")
    return (f"Its {SNAPSHOT_DIR}/ was made read-only by this program: run "
            f"chmod -R u+w {shlex.quote(str(rundir))} before you delete it")


def bootstrap(rundir: Path, job: Path | None, limits: dict | None = None, *,
              untrusted: bool = False) -> None:
    """Classify the target and, where there is no committed run, plan one, with ``limits``
    written beside it as ``limits.json`` when given.

    The classification deletes nothing it has not examined:

    ==============================  ==========================================
    on disk                         action
    ==============================  ==========================================
    ``<rundir>/units.json``         a committed run — resume
    ``<rundir>``, no ``units.json`` refused **by name**; nothing is deleted
    only ``<rundir>.partial``       planning never committed — remove and plan
    both                            ``<rundir>`` wins; the partial is removed
    neither                         a new run — plan
    ==============================  ==========================================

    Planning happens in ``<rundir>.partial`` and is committed by ``os.replace`` onto
    ``<rundir>``, which does not exist — so the directory move is a plain rename, which
    every supported platform performs. Replacing an *existing* directory is what Windows
    refuses, and the table above never does that.
    """
    partial = rundir.with_name(rundir.name + PARTIAL_SUFFIX)
    # Asked of the host with a refusal available, because the answer decides whether this
    # directory is a committed run or a fresh place to plan into. Read as "no committed run"
    # a refusal here plans a second time over a run that is already under way.
    if _present(rundir / engine.UNITS_FILE_NAME):
        if _present(partial):
            # The committed run wins. The partial is this program's own uncommitted
            # scratch and nothing has ever read it.
            remove_tree(partial, partial.parent)
        return
    if _present(rundir):
        # ASCII only: this is read on whatever console the operator has, and a console that
        # takes only ASCII would print an escape where the command should be.
        message = (f"{rundir} exists and holds no {engine.UNITS_FILE_NAME}, so it is an "
                   f"interrupted plan or somebody else's directory; it is refused by name "
                   f"and nothing in it is deleted - move it aside and run again")
        if _is_directory(rundir / SNAPSHOT_DIR):
            message += ". " + read_only_snapshot_text(rundir, windows=os.name == "nt")
        raise DriverError(message)
    if job is None:
        raise DriverError(
            f"{rundir} does not exist and no --job was given, so there is nothing to plan")
    if _present(partial):
        remove_tree(partial, partial.parent)
    try:
        partial.mkdir(parents=True)
    except OSError as exc:
        raise DriverError(f"cannot create {partial}: {exc}") from exc
    # Copied in. The driver never treats a file already sitting in the target as its
    # input: a run directory is what this program writes, not a place to leave things.
    try:
        shutil.copyfile(job, partial / engine.JOB_FILE_NAME)
    except OSError as exc:
        remove_tree(partial, partial.parent)
        raise DriverError(f"cannot copy the job file into {partial}: {exc}") from exc
    code, out, err = _engine_stage("plan", str(partial / engine.JOB_FILE_NAME),
                                   "--rundir", str(partial),
                                   *(["--untrusted"] if untrusted else []))
    if code != 0:
        remove_tree(partial, partial.parent)
        raise DriverError(f"plan refused this job and nothing was committed:\n{err or out}")
    # The interview's record of which job fields nobody stated, where it wrote one beside the
    # job. Copied AFTER plan and never before: ``check_rundir`` refuses a run directory
    # holding anything but the job being loaded, and widening that guard to admit this file
    # would admit every other one too. Absent is the ordinary case and not a failure — a job
    # handed in ready-made has no notes — so nothing here refuses a run for the want of it.
    notes = job.with_name(engine.JOB_NOTES_FILE_NAME)
    if _present(notes):
        try:
            shutil.copyfile(notes, partial / engine.JOB_NOTES_FILE_NAME)
        except OSError as exc:
            remove_tree(partial, partial.parent)
            raise DriverError(
                f"cannot copy {notes} into {partial}: {exc}; it records which job fields the "
                f"interview chose, and a run that dropped it would report that nothing did"
            ) from exc
    # After plan for the same reason as the notes, and before the rename, so no committed
    # run directory is ever without the limits its later stages are planned against.
    if limits is not None:
        try:
            engine.write_json(partial / engine.LIMITS_FILE_NAME, limits)
        except (OSError, engine.ReviewPanelError) as exc:
            remove_tree(partial, partial.parent)
            raise DriverError(f"cannot write the run's limits into {partial}: {exc}") from exc
    # **Hardened before the rename commits**, so a committed run directory is always a
    # hardened one and there is no window in which readers could be measured against a tree
    # anything can still write to. Done here rather than by the engine because the engine
    # writes the snapshot as one of several outputs and this is a property of the whole run.
    harden_snapshot(partial / SNAPSHOT_DIR)
    try:
        os.replace(partial, rundir)
    except OSError as exc:
        raise DriverError(
            f"cannot commit the planned run directory onto {rundir}: {exc}") from exc
    _progress(rundir, f"planned {len(_units(rundir))} units")


def limits_document(lanes: dict[str, LaneSpec]) -> dict:
    """``limits.json`` for these lanes: the engine's defaults under each lane's own."""
    return engine.limits_document({lane: spec.limits for lane, spec in lanes.items()})


def sync_limits(rundir: Path, document: dict) -> bool:
    """Write ``limits.json`` where it is absent or records other limits, and say whether it
    did. Every unit records the limits it was planned under, so a rewrite reaches only the
    units planned after it."""
    path = rundir / engine.LIMITS_FILE_NAME
    if _read_json(path) == document:
        return False
    _write_json(path, document)
    return True


def refuse_an_old_run_before_reported(rundir: Path) -> None:
    """Refuse a run directory planned before run formats were recorded, unless it reached
    ``reported``. Its units carry none of what this driver's later stages read, so resumed
    here it would be finished by stages it was not planned for."""
    if engine.read_run_format(rundir) is not None:
        return
    marker = _marker(rundir)
    if marker == engine.REPORTED_STAGE:
        return
    raise DriverError(
        f"{rundir} has no {engine.RUN_FORMAT_FILE_NAME}, so it was planned by v2026.10.0 or "
        f"earlier, and it stopped at stage {marker!r}, before {engine.REPORTED_STAGE!r}. "
        f"This driver does not resume such a run: finish it with the v2026.10.0 driver, "
        f"then run `resynthesize` on it with this one")


# The claims the engine's stages take on a run directory. Enumerated rather than swept: a
# `.lock` this list does not name is not this program's to remove.
ENGINE_STAGE_CLAIMS = ("route", "cluster", "merge", "merge-check", "synthesize", "report")


def clear_engine_claims(rundir: Path) -> list[str]:
    """Remove the stage claims a killed engine stage left, and name what was cleared.

    **A per-stage claim has a cost: a hard-killed stage strands it and the next run refuses
    by name until somebody removes it.** What removes it safely is a process that owns the
    run from end to end, which is this one. So this is where the reconciliation belongs,
    and the run lock is exactly what makes it safe: a driver that holds it knows no other
    driver is running a stage, and the engine's stages run only in-process, so a claim
    still on disk is one nobody is holding. The engine cannot reason that way about itself,
    which is why it refuses instead.

    Only a regular file, and only one of the enumerated names: a directory or a link at that
    path is something else, and it is left for the engine to refuse by name.

    A claim this cannot examine or cannot remove is passed over, and that decides nothing:
    the stage that runs next meets the same file, refuses over it by name, and says so. This
    clears a claim to spare an operator that refusal — it never authorizes the stage.
    """
    cleared = []
    for stage in ENGINE_STAGE_CLAIMS:
        claim = rundir / f"{stage}{engine.STAGE_LOCK_SUFFIX}"
        try:
            if not claim.is_file() or claim.is_symlink():
                continue
            claim.unlink()
        except OSError:
            continue
        cleared.append(claim.name)
    return cleared


def _engine_stage(*argv: str) -> tuple[int, str, str]:
    """Run one engine stage **in-process** and return ``(code, stdout, stderr)``.

    In-process is the requirement, not a convenience: a stage run as a child would outlive
    a driver that was killed, and then two processes would be writing one run directory
    while the lock says one owns it. The engine's entry point is called directly and its
    two streams are captured so the driver can put them in its own output.
    """
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = engine.main(list(argv))
    except SystemExit as exc:  # pragma: no cover - the engine returns rather than exits
        code = exc.code if isinstance(exc.code, int) else 1
    except engine.ReviewPanelError as exc:
        return 2, out.getvalue(), f"{exc}\n"
    return int(code), out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------- #
# 3. the attempt protocol
# --------------------------------------------------------------------------- #
ARGV_NAME = "argv.json"
STATUS_NAME = "status.txt"
# The supervisor's stderr, kept per attempt. Its one status line goes to stdout; what it
# says when it cannot get that far -- a usage error from a flag it does not know, a
# traceback -- goes here, and is the only account of a supervisor that ended silently.
STDERR_NAME = "stderr.txt"
# How much of that stderr an ended-silently status carries. A tail, because the reason
# is at the end of a traceback and a usage error is short.
STDERR_TAIL_BYTES = 2000
TRANSCRIPT_NAME = "transcript.md"
DISPLAY_NAME = "display.log"
REPLY_NAME = "reply.json"
DISPOSITION_NAME = "disposition.json"
RESOLUTION_NAME = "resolution.json"
LANDED_NAME = "landed.json"
# The operator's decision about a whole unit, written once, beside that unit's attempts.
# Distinct from an attempt's `resolution.json`, which is about one launch.
UNIT_RESOLUTION_NAME = "unit-resolution.json"

ADJUDICATED, RESOLVED, DECIDED = "adjudicated", "resolved", "decided"
ORPHAN_CLAIM, RUNNING, UNCERTAIN = "orphan-claim", "running", "uncertain"

# Grace **authorizes nothing.** Its expiry only moves an attempt to `uncertain`, which
# quarantines its unit and keeps its capacity reservation, because the worker may still be
# alive. It is not a license to re-spawn, and no code path treats it as one.
GRACE_DEFAULT = 120.0

# What one attempt may make the supervisor hold. Generous enough that no real reply reaches
# it — the extractor scans the last four megabytes of a transcript, so a bound below that
# would throw away text the landing would have read — and finite, because four hundred
# attempts with no bound at all is a program whose memory is one worker's to choose.
MAX_CAPTURE_BYTES_DEFAULT = 8 << 20

ACCEPTED, REFUSED, NO_REPLY = "accepted", "refused", "no-reply"
WORKER_FAILED, LAUNCH_FAILED = "worker-failed", "launch-failed"
PROVIDER_UNAVAILABLE, INFRASTRUCTURE = "provider-unavailable", "infrastructure"
OPERATOR_FAILED, OPERATOR_RETRY = "operator-failed", "operator-retry"
OUTCOMES = (ACCEPTED, REFUSED, NO_REPLY, WORKER_FAILED, LAUNCH_FAILED,
            PROVIDER_UNAVAILABLE, INFRASTRUCTURE, OPERATOR_FAILED, OPERATOR_RETRY)
# The outcomes adjudication can only reach by reading a supervisor's status record, which
# makes each of them a proof that the supervisor ran. An operator's resolution is not one:
# it is a person deciding what to do about an attempt nobody could account for, and the
# run's provenance reports what executed, not what was given up on.
_FROM_A_STATUS = frozenset({ACCEPTED, REFUSED, NO_REPLY, WORKER_FAILED,
                            PROVIDER_UNAVAILABLE, INFRASTRUCTURE})

# What a status line's text has to name for the failure to be storage rather than the
# worker's. A full disk reaches the caller as `routing failed: [Errno 28] ...`; filed as a
# worker failure it charges the unit's failure allowance, and once that allowance is
# spent `error.txt` becomes the unit's answer, over the host running out of room.
# The phrases, matched anywhere and in any case: each is several words and names nothing
# else. The errno NAMES are matched separately, as whole upper-case tokens -- `eio` is
# inside `fileio.c`, `audio` and a user called Deion. A match files the attempt as
# infrastructure, charges the unit nothing and pauses the run for the volume, so prose that
# only quotes such a path must not match.
_STORAGE_PHRASES = ("no space left", "read-only file system", "disk quota exceeded")
_STORAGE_NAME_TEXT = re.compile(r"\b(?:ENOSPC|EROFS|EIO|EDQUOT)\b")
# The same four faults as the numbers a message carries them by. Matched with the number
# ENDED rather than as bare text, because `errno 5` is a prefix of `errno 51` and of every
# other number that starts with it: read as a substring, a fault that is not one of these
# four pauses a run that should have refused it.
_STORAGE_ERRNO_TEXT = re.compile(
    r"errno\s*(?:" + "|".join(
        str(code) for code in sorted(
            code for code in (getattr(errno, name, None)
                              for name in ("ENOSPC", "EROFS", "EIO", "EDQUOT"))
            if code is not None)) + r")\b")
# The same four faults as numbers, for an exception this program caught itself rather than
# a line of prose a supervisor printed. Asked first, because an error number is what the
# host actually said and the text beside it is the C library's translation of it, which a
# locale may have changed.
_STORAGE_ERRNOS = frozenset(
    code for code in (getattr(errno, name, None)
                      for name in ("ENOSPC", "EROFS", "EIO", "EDQUOT"))
    if code is not None)


def _names_storage_fault(text: str) -> bool:
    """Whether some prose names one of the four faults that are the host's and not a
    worker's. One matcher for both callers — a supervisor's status line and this program's
    own failed write — so the two can never disagree about what a full disk looks like."""
    lowered = text.lower()
    if any(phrase in lowered for phrase in _STORAGE_PHRASES):
        return True
    if _STORAGE_NAME_TEXT.search(text) is not None:
        return True
    return _STORAGE_ERRNO_TEXT.search(lowered) is not None


def _is_storage_exception(exc: BaseException) -> bool:
    """Whether this failure is the disk's.

    The error number is asked of the whole chain rather than the outermost exception: the
    engine's writers wrap an ``OSError`` in a refusal of their own, so the number that says
    ENOSPC is one or two links down. The text is the fallback, for a host or a wrapper that
    kept only the message.
    """
    seen, current = 0, exc
    while current is not None and seen < 8:
        if isinstance(current, OSError) and current.errno in _STORAGE_ERRNOS:
            return True
        current = current.__cause__ or current.__context__
        seen += 1
    return _names_storage_fault(str(exc))


def _host_refused(exc: BaseException) -> OSError | None:
    """The host's refusal underneath a failure of some other type, or ``None``.

    **The four storage errnos are not the only refusals.** A permission taken off a
    record, a sharing violation, a mount that went away: each is a read that could not be
    made, and none of them says anything about the thing being read. The engine wraps them
    in a refusal of its own, so the ``OSError`` that carries the answer is one or two links
    down the chain — asked the same way :func:`_is_storage_exception` asks, and for the same
    reason.

    An absence is not a refusal: ``ENOENT`` means the file is genuinely not there, which is
    an answer, and a caller that meets one is deciding from a fact rather than from silence.
    """
    seen, current = 0, exc
    while current is not None and seen < 8:
        if isinstance(current, OSError) and not _absent(current):
            return current
        current = current.__cause__ or current.__context__
        seen += 1
    return None


# What the supervisor says when it could not hold a line whole. Matched rather than
# imported: the two ship as separate skills, either can be installed without the other, and
# an import across that line would make each one's presence the other's requirement.
_CAPTURE_OVERFLOW = "capture overflow"

# Replay-derived allowances. Every one of these is counted from the
# dispositions on disk; none is stored, so a resumed run reaches the same numbers.
REPLY_ALLOWANCE = 1        # re-dispatches charged by `refused` and `no-reply`
FAILURE_ALLOWANCE = 2      # re-dispatches charged by `worker-failed` and `launch-failed`
CHARGING_ATTEMPTS = 4      # charging attempts, then `error.txt`
LAUNCH_CEILING = 8         # launches of any kind, then the unit is QUARANTINED, not failed

_CHARGES_REPLY = frozenset({REFUSED, NO_REPLY})
_CHARGES_FAILURE = frozenset({WORKER_FAILED, LAUNCH_FAILED})


@dataclass(frozen=True)
class Attempt:
    unit: str
    index: int
    path: Path
    argv: dict | None
    status: dict | None
    disposition: dict | None
    resolution: dict | None
    state: str

    @property
    def name(self) -> str:
        return f"a{self.index}"


def attempt_dirs(rundir: Path, unit: str) -> list[Path]:
    """Every claimed attempt directory of one unit, in launch order.

    Enumerated by name rather than by a counter: the counter would be a second authority,
    and a crash between incrementing it and claiming the directory would hand the same
    name to two spawns.

    **An enumeration that failed is not a unit with no attempts.** Every guard downstream —
    eligibility, the capacity count, the reclamation sweep — reads an empty list as
    "nothing is running here", so a refused `iterdir` authorizes a second live attempt and
    the deletion of the first one's input, output and working directories. The guard on the
    record cannot help: this is what finds the record.
    """
    base = rundir / engine.DISPATCH_DIR / unit
    try:
        entries = list(base.iterdir())
    except OSError as exc:
        if _absent(exc):
            return []
        raise _refused(base, exc, action="enumerated") from exc
    found = []
    for entry in entries:
        # The same rule one level in. An `a<k>` the host will not describe is not an entry
        # that is no attempt: dropped here it is dropped from eligibility, from the capacity
        # count and from the reclamation sweep, which is the hole the guarded listing above
        # exists to close, reopened on a single entry.
        if re.fullmatch(r"a\d+", entry.name) and _is_directory(entry):
            found.append(entry)
    return sorted(found, key=lambda path: int(path.name[1:]))


GRANT_PREFIX, GRANT_SUFFIX = "grant-", ".json"


def grant_files(base: Path) -> list[Path]:
    """This unit's operator grant records, by name, oldest name first.

    **Listed rather than globbed.** ``Path.glob`` swallows a directory it may not list and
    answers the empty set, which is the same answer as a unit nobody granted anything: the
    grant an operator wrote disappears and the unit stays quarantined at a ceiling they
    already raised, and the NEXT grant is written under a name this one already holds,
    replacing it. A directory that is genuinely not there holds no grants; anything else
    the host will not do stops the run.
    """
    try:
        names = os.listdir(base)
    except OSError as exc:
        if _absent(exc):
            return []
        raise _refused(base, exc, action="enumerated") from exc
    return sorted(base / name for name in names
                  if name.startswith(GRANT_PREFIX) and name.endswith(GRANT_SUFFIX))


def read_status(path: Path) -> dict | None:
    """The supervisor's decided outcome, or ``None`` where there is not one yet.

    ``status.txt`` is created empty by the redirect, so absent, empty and truncated are one
    state and the predicate is **a complete, valid status record** rather than a file
    existing. The supervisor contracts to print exactly one JSON line, last, flushed; this
    reads the last line that parses as an object carrying ``status``, so a partially
    written line is simply not a record.

    **One of the two places that tolerates an unreadable file, and here is why.** Everywhere
    else a refused read raises, because answering it as an absence authorizes something —
    a deletion, a charge, a second attempt. This authorizes nothing: no status is what an
    attempt still running looks like, so the attempt stays counted against its lane, drifts
    to `uncertain` when its window passes, and quarantines its unit for an operator. Every
    outcome of not knowing is the cautious one.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict) and isinstance(obj.get("status"), str):
            return obj
    return None


def _record_absent(path: Path) -> bool:
    """Whether ``path`` is genuinely not there, as opposed to there and unreadable.

    :func:`_read_json` answers ``None`` for both, which is right for every reader that only
    wants the record — but not for a caller about to act on the record's ABSENCE. A host
    that refused the read has not said the file is missing, and treating its refusal as an
    absence is how a deletion gets authorized by a record nobody could read.
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        # The host would not say. Present is the answer that authorizes nothing.
        return False
    return False


def _argv_complete(raw: object) -> bool:
    """Whether ``argv.json`` is the full spawn record. Written atomically before the
    launch, so anything less means the claim was made and the launch never described —
    which is an ``orphan-claim`` and never something to adjudicate."""
    if not isinstance(raw, dict):
        return False
    required = ("argv", "adapter", "lane", "account", "generation", "permission",
                "cwd", "kind", "probe", "spawn_time", "deadline", "token", "transcript")
    return all(key in raw for key in required)


def read_attempt(rundir: Path, unit: str, path: Path, *, grace: float,
                 now: float | None = None) -> Attempt:
    """One attempt's whole state, read from disk.

    The order of the tests is the contract. A resolution is read **before** a status,
    because an operator's decision takes precedence over a status arriving after it; and
    both are read before any clock, because a clock only ever decides between *running* and
    *uncertain* and never decides an outcome.
    """
    now = _now() if now is None else now
    argv = _read_json(path / ARGV_NAME)
    status = read_status(path / STATUS_NAME)
    disposition = _read_json(path / DISPOSITION_NAME)
    resolution = _read_json(path / RESOLUTION_NAME)
    index = int(path.name[1:])
    if isinstance(disposition, dict) and disposition.get("outcome") in OUTCOMES:
        state = ADJUDICATED
    elif isinstance(resolution, dict) and resolution.get("action") in ("retry", "fail"):
        state = RESOLVED
    elif status is not None:
        state = DECIDED
    elif not _argv_complete(argv):
        state = ORPHAN_CLAIM
    else:
        window = float(argv["spawn_time"]) + float(argv["deadline"]) + grace
        state = RUNNING if now <= window else UNCERTAIN
    return Attempt(unit=unit, index=index, path=path,
                   argv=argv if isinstance(argv, dict) else None,
                   status=status,
                   disposition=disposition if isinstance(disposition, dict) else None,
                   resolution=resolution if isinstance(resolution, dict) else None,
                   state=state)


def read_attempts(rundir: Path, unit: str, *, grace: float,
                  now: float | None = None) -> list[Attempt]:
    now = _now() if now is None else now
    return [read_attempt(rundir, unit, path, grace=grace, now=now)
            for path in attempt_dirs(rundir, unit)]


# --------------------------------------------------------------------------- #
# 5.1 extraction — the closing object, or nothing
# --------------------------------------------------------------------------- #
_CLOSING_FENCE = re.compile(r"\n?[ \t]*`{3,}[ \t]*\Z")
# A transcript is bounded by the supervisor, but a pathological one must not turn into a
# quadratic scan. Both bounds are generous enough that no real reply reaches them.
_EXTRACT_TAIL_BYTES = 4 << 20
_EXTRACT_MAX_STARTS = 20000


def closing_object(transcript: str) -> str | None:
    """The JSON object that is the **last non-whitespace content** of ``transcript``.

    Returned as the exact substring, so the reply is copied byte for byte and never
    repaired. A closing code fence is allowed after it, because the worker contract asks
    for the object last and a runtime may wrap it.

    **Anything else after it means there is no closing object.** Reaching further back
    would land an earlier example as the unit's answer, which is the one failure mode worth
    more than every reply this rule costs: an example in the middle of a transcript parses
    perfectly and says something nobody claimed.
    """
    tail = transcript[-_EXTRACT_TAIL_BYTES:] if len(transcript) > _EXTRACT_TAIL_BYTES \
        else transcript
    tail = tail.rstrip()
    tail = _CLOSING_FENCE.sub("", tail).rstrip()
    # A fast path and nothing more. The rule is the decode below consuming the tail to its
    # last character, which no tail ending in anything else can satisfy; this only saves
    # scanning a long transcript that obviously cannot qualify. Removing it changes no
    # answer, which is why the rule is asserted against the decode and not against this.
    if not tail.endswith("}"):
        return None
    decoder = json.JSONDecoder()
    starts = 0
    index = tail.find("{")
    while index != -1:
        starts += 1
        if starts > _EXTRACT_MAX_STARTS:
            return None
        try:
            value, end = decoder.raw_decode(tail, index)
        except (ValueError, RecursionError):
            value, end = None, -1
        if isinstance(value, dict) and end == len(tail):
            return tail[index:end]
        index = tail.find("{", index + 1)
    return None


# --------------------------------------------------------------------------- #
# 3.4 dispositions — adjudicate once, immutably
# --------------------------------------------------------------------------- #
def _fault_text(status: dict) -> str:
    """Everything a status line says about why it failed, lower-cased for matching.

    ``terminal_detail`` is the supervisor's opt-in field carrying the terminal event's own
    error text; ``reason`` is what every caller has always received. Both are read, so this
    classifies as well as the supervisor lets it and no better.
    """
    parts = [str(status.get(key, "") or "") for key in ("reason", "terminal_detail")]
    return " ".join(parts).lower()


def _is_storage_fault(status: dict) -> bool:
    return _names_storage_fault(_fault_text(status))


def _is_capture_overflow(status: dict) -> bool:
    """Whether the supervisor could not hold what the worker produced.

    The one thing that must not happen here is a silently shorter transcript being landed as
    a unit's answer, so the supervisor refuses to shorten one and says so instead. Read as a
    worker failure this would charge a unit for the size of somebody's output; it is
    infrastructure, it charges nothing, and the unit is tried again.
    """
    return _CAPTURE_OVERFLOW in _fault_text(status)


# The supervisor's own refusals, verbatim from review_runner.py. Matched against `reason`,
# which is otherwise never matched (see `_terminal_detail`): that rule keeps a PROVIDER's
# prose from being classified through this supervisor's account of it, and these strings
# are the supervisor's account of ITSELF -- fixed text, written before any worker ran.
# A backend whose entry no longer matches the digest this run pinned: the supervisor's
# reason already says what to do, and it is not the adapter file that needs fixing.
_BACKEND_CHANGED = "changed since the run pinned it"
# A backends file that went missing, stopped parsing, or lost the lane's entry while the run
# was going: the supervisor refuses before any worker starts, so it is infrastructure, and a
# unit's attempts are not spent on a file somebody is editing.
_BACKENDS_FILE_REFUSALS = ("there is no backends file at", "the backends file ",
                           "no backend named ")
_SUPERVISOR_REFUSALS = ("reviewer CLI not found on PATH", "launch failed:",
                        "is a relative path and --cwd was given", _BACKEND_CHANGED,
                        *_BACKENDS_FILE_REFUSALS)


def _backends_file() -> str:
    """The backends file the supervisor reads, spelled as it spells it in a refusal about an
    entry: through `Path`, which turns `C:/x` into `C:\\x` on Windows and drops a repeated
    separator, so the text matches what the supervisor printed."""
    override = os.environ.get(BACKENDS_ENV_VAR)
    return str(Path(override) if override
               else Path.home() / ".portable-agent-skills" / "backends.json")


def _is_supervisor_refusal(status: dict) -> bool:
    """Whether the supervisor refused to start a worker at all, in its own words. A refusal
    naming the backends file is one: a malformed entry is reported against the file's path."""
    reason = status.get("reason")
    return isinstance(reason, str) and (
        any(mark in reason for mark in _SUPERVISOR_REFUSALS) or _backends_file() in reason)


def _is_supervisor_exit(status: dict) -> bool:
    """Whether this record was written by the driver for a supervisor that exited without
    one. The field is the driver's, never the supervisor's, so its presence is the test."""
    return "supervisor_exit" in status


def _stderr_tail(path: Path) -> str:
    """The last ``STDERR_TAIL_BYTES`` of a supervisor's stderr or a worker's display log,
    or an empty string.

    Tolerant of a refused read, like :func:`read_status` and for the same reason: this
    decides nothing, it only explains, and an explanation that could not be read is an
    empty one rather than a stop.
    """
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - STDERR_TAIL_BYTES))
            return handle.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


LOG_HINT_CHARS = 400
# What every line the supervisor writes into a display log of its own begins with.
SUPERVISOR_LINE_PREFIX = "[review_runner]"


def _log_hint(attempt_path: Path | None, lead: str = "The latest of them ended") -> str:
    """The end of one attempt's display log, quoted for a pause message, or ``""``.

    **Said, never classified.** A failure that "explained nothing" usually explained itself
    on stderr, which reaches the display log and no status field, and the operator has to
    read it to fix the lane. Fed back into adjudication it would make every such failure
    explained and the breaker would never fire, so it goes into the message and nowhere
    else.
    """
    if attempt_path is None:
        return ""
    log = attempt_path / DISPLAY_NAME
    # The supervisor's own lines are its account of the run, not the worker's, and its
    # closing line would otherwise take one of the two this quotes.
    lines = [line.strip() for line in _stderr_tail(log).splitlines()
             if line.strip() and not line.startswith(SUPERVISOR_LINE_PREFIX)]
    if not lines:
        return ""
    tail = " / ".join(lines[-2:])
    if len(tail) > LOG_HINT_CHARS:
        tail = "..." + tail[-LOG_HINT_CHARS:]
    # A worker's output is in any script at all, and the console this is said on may only
    # take ASCII; a message that cannot be written would stop the run it is describing.
    tail = tail.encode("ascii", "backslashreplace").decode("ascii")
    return f" {lead}: {tail} (in {log})."


def _reply_hint(attempt_path: Path | None, transcript: str | None,
                lead: str = "The latest of them replied") -> str:
    """The end of one attempt's reply, quoted for a pause over what it said, or the end of
    its display log where it said nothing.

    **A reply that failed is quoted from the reply.** A streaming runtime's display log ends
    with its accounting record, so its last line is token counts, and the sentence saying
    why the command could not do the task is in the transcript. ``transcript`` is the path
    the attempt RECORDED: a unit's reply is collected under its opaque token, not beside
    its display log."""
    if attempt_path is None:
        return ""
    if not transcript:
        return _log_hint(attempt_path)
    transcript = Path(transcript)
    try:
        text = " ".join(transcript.read_text(encoding="utf-8", errors="replace").split())
    except OSError:
        text = ""
    if not text:
        return _log_hint(attempt_path)
    if len(text) > LOG_HINT_CHARS:
        text = "..." + text[-LOG_HINT_CHARS:]
    text = text.encode("ascii", "backslashreplace").decode("ascii")
    return f" {lead}: {text} (in {transcript})."


def _terminal_detail(status: dict) -> str | None:
    """The terminal event's own error text, or ``None`` where the failure named nothing.

    Read only from the supervisor's opt-in field, never from ``reason``: ``reason`` is this
    supervisor's own account of what it saw — "reviewer exited 1" — and matching a
    provider's wording against it would classify one program's prose as another's.
    """
    detail = status.get("terminal_detail")
    if isinstance(detail, str) and detail.strip():
        return detail
    return None


def _explains_nothing(status: dict) -> bool:
    """Whether this failure explained itself nowhere.

    **Unclassifiable is not benign.** A terminal failure carrying no detail at all — the
    shape an outage takes when the CLI writes its reason to stderr — is the worker's once
    and the provider's twice, because two unexplained terminal failures in one generation
    are far likelier to be an outage than two bad answers.

    Asked only of a status that CARRIES the field. A supervisor that was never asked for the
    detail has not said the failure explained nothing; it has said nothing, and counting its
    silence would pause a provider over a flag nobody passed.

    **An event name is not explanatory text.** The supervisor's last extraction rule falls
    back to the terminal event's type, so a failure whose whole event is
    ``{"type": "turn.failed"}`` arrives here carrying the string ``turn.failed`` — which
    names the failure and explains nothing about it. Read as an explanation it makes every
    such failure classifiable, so this count never reaches two and the breaker never fires
    on the exact outage it exists for. The supervisor says which rule answered, and only a
    message is an explanation.
    """
    if "terminal_detail" not in status:
        return False
    return (_terminal_detail(status) is None
            or status.get("terminal_detail_source") == "event-type")


def _is_provider_fault(status: dict, patterns: Sequence[re.Pattern]) -> bool:
    detail = _terminal_detail(status)
    return detail is not None and any(pattern.search(detail) for pattern in patterns)


def _lane_of(ctx: "Run", attempt: Attempt) -> str:
    """The lane an attempt ran on. A smoke attempt answers for no unit, so its own record
    is the only place that names it."""
    if (attempt.argv or {}).get("smoke"):
        return str((attempt.argv or {}).get("lane", "?"))
    return ctx.unit_row(attempt.unit).get("lane", "?")


def _failed_status_outcome(ctx: "Run", attempt: Attempt, status: dict, record: dict,
                           act: bool = True) -> None:
    """Fill ``record`` with the outcome of an attempt whose supervisor did not report
    ``ok``: the volume's, the supervisor's, the provider's, or else the worker's. With
    ``act`` false the supervisor's failures are recorded and pause nothing: a smoke a killed
    driver left ran a command this run may no longer have."""
    # **The order is the contract, and storage comes first.** A host that ran out of
    # room is never the provider's fault or the worker's — and a full disk read as a
    # provider fault would pause that account, spend the run's three probes against
    # it and drain, all while the thing to fix is the volume. Then the provider,
    # whose wording the configuration declares; and only what is left is the
    # worker's. A failure that named nothing at all is the worker's too, but it is
    # MARKED, so the replay can see that this run has twice been told nothing.
    if _is_storage_fault(status):
        record["outcome"] = INFRASTRUCTURE
        # Read back by the run's own reconciliation, which is where a storage fault
        # turns into a stop. Kept as a field of the record rather than a fact in
        # memory, so a resumed run can see which attempts met one.
        record["storage_fault"] = True
    elif _is_capture_overflow(status):
        record["outcome"] = INFRASTRUCTURE
    elif _is_supervisor_refusal(status):
        # The supervisor never launched a worker: the lane's command names a program
        # that is not on PATH, or one that could not be started. That is the
        # adapter's mistake, not the unit's, so it is filed as infrastructure, not
        # as a worker failure: it charges nobody and spends none of the unit's
        # failure allowance, whose exhaustion makes `error.txt` the unit's final
        # answer. The run pauses where the operator can fix the adapter and run the
        # same command again.
        record["outcome"] = INFRASTRUCTURE
        record["supervisor_refusal"] = True
        lane = _lane_of(ctx, attempt)
        reason = str(status.get("reason"))
        if _BACKEND_CHANGED in reason:
            advice = ""
        elif (any(mark in reason for mark in _BACKENDS_FILE_REFUSALS)
              or _backends_file() in reason):
            advice = (" Restore or repair the backends file, then run the same "
                      "command again")
        else:
            advice = (" Fix that lane's command in the adapter file, then run the "
                      "same command again")
        if act:
            ctx.request_pause(
                f"lane {lane}'s supervisor could not start a worker for {attempt.unit}: "
                f"{reason}. Nothing was charged.{advice}")
    elif _is_supervisor_exit(status):
        # The supervisor ended without saying what happened to its worker, which
        # is nobody's answer: not the worker's, which may have finished or never
        # started, and not the provider's. Charged to nobody, and the run stops,
        # because the one way this happens in practice -- a supervisor that
        # crashes before its status line -- happens to every attempt alike,
        # and a run that carried on would spend every unit's launches on it. The
        # stderr tail is the whole account there is, so it is in the reason.
        record["outcome"] = INFRASTRUCTURE
        record["supervisor_exit"] = status.get("supervisor_exit")
        lane = _lane_of(ctx, attempt)
        tail = str(status.get("stderr_tail") or "").strip()
        if act:
            ctx.request_pause(
                f"lane {lane}'s supervisor exited {status.get('supervisor_exit')} for "
                f"{attempt.unit} {attempt.name} without reporting a status. Nothing was "
                f"charged. Its stderr ends: {tail or '(nothing)'}. Fix what it names, "
                f"then run the same command again")
    elif _is_provider_fault(status, ctx.fault_patterns(attempt)):
        record["outcome"] = PROVIDER_UNAVAILABLE
    else:
        record["outcome"] = WORKER_FAILED
        if _explains_nothing(status):
            record["unexplained"] = True
    record["reason"] = str(status.get("reason") or status.get("status") or "")
    detail = _terminal_detail(status)
    if detail is not None:
        record["terminal_detail"] = detail


def adjudicate(ctx: "Run", attempt: Attempt) -> dict:
    """Decide one attempt's outcome and write ``disposition.json``, once, immutably.

    **Every category is read from the status record first and the transcript only after**,
    so the categories cannot overlap. A missing transcript is never evidence of a failed
    launch: the launch either produced a status record or it did not, and that question is
    settled before anything on disk beside it is opened.
    """
    record: dict = {"attempt": attempt.name, "unit": attempt.unit,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}
    if (attempt.argv or {}).get("probe"):
        record["probe"] = True
    if attempt.state == RESOLVED:
        action = attempt.resolution.get("action")
        record["outcome"] = OPERATOR_RETRY if action == "retry" else OPERATOR_FAILED
        record["reason"] = str(attempt.resolution.get("reason", ""))
        record["stopped_confirmed"] = bool(attempt.resolution.get("stopped_confirmed"))
        # A status that arrives after an operator has decided is recorded and never
        # adjudicated: the operator's record is the one that stands.
        record["superseded_status"] = attempt.status is not None
    else:
        status = attempt.status or {}
        if status.get("status") != "ok":
            _failed_status_outcome(ctx, attempt, status, record)
        else:
            # The path this attempt RECORDED, never one rebuilt from the unit's name: the
            # reply is collected under the attempt's opaque token, which is the only place
            # the worker was ever told about.
            transcript = Path((attempt.argv or {}).get("transcript", ""))
            try:
                text = transcript.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                record["outcome"] = INFRASTRUCTURE
                record["reason"] = f"the transcript could not be read: {exc}"
                if _is_storage_exception(exc):
                    record["storage_fault"] = True
                text = None
            if text is not None:
                found = closing_object(text)
                if found is None and status.get("capture_truncated"):
                    # **A closing object larger than the retained tail is infrastructure,
                    # never an older object.** The extractor already refuses to reach past
                    # the end of a transcript, so the reply is simply gone — and calling
                    # that `no-reply` would charge the unit's reply allowance for a bound
                    # this program set. Truncation drops from the front, so a transcript
                    # that still ENDS in its object lands normally and never reaches here.
                    record["outcome"] = INFRASTRUCTURE
                    record["reason"] = ("the reply was larger than the supervisor retained, "
                                        "so its closing object was cut; an earlier object "
                                        "is never promoted in its place")
                elif found is None:
                    record["outcome"] = NO_REPLY
                    record["reason"] = ("the transcript does not end with a JSON object, "
                                        "so nothing in it is this unit's answer")
                else:
                    _write_text(attempt.path / REPLY_NAME, found)
                    try:
                        outcome = engine.check_result(ctx.rundir, attempt.unit,
                                                      json.loads(found))
                    # `RecursionError` alongside the engine's own refusals: a reply nested
                    # thousands deep raises it rather than a ValueError, and one escaping
                    # here would end the whole run over one worker's answer.
                    except (engine.ReviewPanelError, ValueError, RecursionError,
                            OSError) as exc:
                        # **The check reads the run directory, so it can fail the way the
                        # volume fails.** `check_result` opens `units.json` and the unit's
                        # own records, and an EIO on any of them arrives here as the
                        # engine's refusal — indistinguishable in type from a reply the
                        # engine rejected. Charged as a rejection it spends the reply
                        # allowance twice and publishes `error.txt`: the disk's fault
                        # becomes the unit's answer, which a storage fault must never be.
                        if _is_storage_exception(exc):
                            record["outcome"] = INFRASTRUCTURE
                            record["storage_fault"] = True
                            record["reason"] = (f"the reply could not be checked because a "
                                                f"read failed: {exc}")
                        else:
                            # **A read that was refused is not a reply that was rejected**,
                            # and the volume's four errnos are not the only way a
                            # read is refused: a permission taken off `areas.json`, a
                            # Windows sharing violation on `units.json`, a mount that went
                            # away. Every one of those arrives here wearing the same type
                            # as a reply the engine would not take, and read as that it
                            # charges the reply allowance for two answers nobody ever
                            # looked at and then publishes `error.txt` as the unit's own.
                            # The refusal stops the run where it stands instead, so
                            # restoring the access and running the same command again
                            # re-checks the reply already on disk and lands it.
                            refusal = _host_refused(exc)
                            if refusal is not None:
                                raise _refused(
                                    Path(getattr(refusal, "filename", None)
                                         or ctx.rundir), refusal) from exc
                            record["outcome"] = REFUSED
                            record["reason"] = str(exc)
                    else:
                        record["outcome"] = ACCEPTED
                        record["reply_path"] = str(
                            (attempt.path / REPLY_NAME).relative_to(ctx.rundir).as_posix())
                        record["rejected"] = list(outcome.rejected)
    # What this disposition means the unit should publish, decided here rather than later,
    # from the replay of every disposition INCLUDING this one. A crash immediately after
    # this write must leave the next pass able to finish the landing without re-deciding
    # anything — which it can only do if the intention is part of the immutable record.
    others = [(att.index, att.disposition)
              for att in read_attempts(ctx.rundir, attempt.unit, grace=ctx.grace)
              if att.disposition is not None and att.index != attempt.index]
    ordered = [record for _index, record
               in sorted([*others, (attempt.index, record)], key=lambda pair: pair[0])]
    record["intended_publication"] = _intended(ordered, ctx.granted(attempt.unit),
                                               ctx.uncharged(attempt.unit, (attempt, record)))
    _write_json(attempt.path / DISPOSITION_NAME, record)
    _progress(ctx.rundir, f"{attempt.unit} {attempt.name} -> {record['outcome']}")
    if record.get("storage_fault"):
        # The half a category cannot carry on its own: `infrastructure` says this attempt
        # charged nothing and is not the unit's answer, and the run still has to stop,
        # because the next write is against the same volume.
        ctx.note_storage_fault(f"{attempt.unit} {attempt.name}: "
                               f"{record.get('terminal_detail') or record.get('reason', '')}")
    return record


# --------------------------------------------------------------------------- #
# 5.3 allowances — derived by replay, never stored
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Budget:
    launches: int
    reply_charges: int
    failure_charges: int
    charging: int
    ceiling: int

    @property
    def exhausted(self) -> bool:
        """Whether the unit has spent its allowances and its answer is ``error.txt``."""
        return (self.reply_charges > REPLY_ALLOWANCE
                or self.failure_charges > FAILURE_ALLOWANCE
                or self.charging >= CHARGING_ATTEMPTS)

    @property
    def at_ceiling(self) -> bool:
        """Whether the non-charging path has run out of room. A unit that reaches it is
        **quarantined, not failed**: repeated infrastructure faults are not its answer."""
        return self.launches >= self.ceiling


def replay(dispositions: Sequence[dict], granted: int = 0, uncharged: int = 0) -> Budget:
    """Count one unit's allowances from the dispositions on disk.

    ``provider-unavailable``, ``infrastructure`` and an operator-authorized retry charge
    nothing **and do not count toward the charging ceiling** — a quota failure on the
    fourth launch must not both charge nothing and exhaust the unit, which is the
    contradiction this shape removes. They still count as launches, which is what the
    separate hard stop bounds.

    ``uncharged`` is how many of this unit's ``no-reply`` attempts charge nothing because
    their lane and mode has not answered (:meth:`Run.uncharged`). The number is derived from
    every unit's dispositions, so it is the caller's to pass.
    """
    # **A probe that failed is the run's question to a paused provider, not the unit's
    # answer, so it charges nothing.** The claim pass hands every probe to the first eligible
    # unit, and charged, the three probes a run allows publish that one unit's error — which
    # no resume undoes. What bounds them is the probe count, not the unit's allowance.
    failed = [d for d in dispositions
              if d.get("outcome") in _CHARGES_FAILURE and not d.get("probe")]
    reply = max(0, sum(1 for d in dispositions if d.get("outcome") in _CHARGES_REPLY)
                - uncharged)
    failure = len(failed)
    charging = reply + failure
    return Budget(launches=len(dispositions), reply_charges=reply,
                  failure_charges=failure, charging=charging,
                  ceiling=LAUNCH_CEILING + granted)


def _intended(dispositions: Sequence[dict], granted: int, uncharged: int = 0) -> str:
    """What the unit should publish given every disposition it holds.

    ``result`` where the last one accepted, ``error`` where the unit has spent its
    allowances, ``none`` while it still has a retry coming. ``uncharged`` is
    :func:`replay`'s.
    """
    if dispositions and dispositions[-1].get("outcome") == ACCEPTED:
        return "result"
    if any(d.get("outcome") == OPERATOR_FAILED for d in dispositions):
        return "error"
    budget = replay(dispositions, granted, uncharged)
    # **Exhaustion first, and the order is the whole point.** A unit can reach both at once
    # — six infrastructure faults and then two replies the engine would not take — and the
    # ceiling asked first answers "quarantine" for a unit that has actually spent its
    # allowances. It then has no intention to publish and no eligibility either, and
    # granting further launches does not repair it, because the grant raises the ceiling
    # and the charging count is what is spent. Exhaustion is terminal; the ceiling is only
    # a stop on the path that charges nothing.
    if budget.exhausted:
        return "error"
    # Quarantine, not failure: repeated infrastructure faults are not the unit's answer.
    # The exit is `resolve-unit`.
    return "none"


# --------------------------------------------------------------------------- #
# 3.5 / 5.2 landing — a disposition is not a landing
# --------------------------------------------------------------------------- #
def unit_dir(rundir: Path, unit: str) -> Path:
    return rundir / engine.UNITS_DIR / unit


def landed(rundir: Path, unit: str) -> dict | None:
    """The record naming which disposition produced this unit's publication, or ``None``.

    **A unit is terminal only when its publication exists and names the disposition that
    produced it.** The publication alone is not enough: a crash between adjudicating and
    publishing must not cost the unit its answer, so a unit whose landing record is absent
    is one the next adoption pass finishes rather than one it walks past.
    """
    record = _read_json(rundir / engine.DISPATCH_DIR / unit / LANDED_NAME)
    if not isinstance(record, dict):
        return None
    which = record.get("publication")
    name = engine.RESULT_NAME if which == "result" else engine.ERROR_NAME
    if which not in ("result", "error") or not _present(unit_dir(rundir, unit) / name):
        return None
    return record


def publish(rundir: Path, unit: str, attempt: Attempt | None, intention: str,
            reason: str = "") -> None:
    """Write the unit's terminal file, then the record naming what produced it.

    Both files land temp-then-``os.replace``. The order matters and is the opposite of the
    intuitive one: the publication first, the record second, so the window a crash can land
    in is "published but unrecorded" — which the next pass finishes idempotently — rather
    than "recorded but unpublished", which would read as terminal with no answer on disk.

    A verifier's result is preceded by its test patches; see :func:`_land_test_patches`.
    """
    target = unit_dir(rundir, unit)
    target.mkdir(parents=True, exist_ok=True)
    result, error = target / engine.RESULT_NAME, target / engine.ERROR_NAME
    # Both guards ask the host with a refusal available. Read as "nothing is there", a
    # refusal lands the opposite terminal file beside the one already on disk, and the unit
    # then carries both a result and an error — the one state the protocol has no reading
    # for, and the state every later pass refuses over without being able to undo.
    if intention == "result":
        if _present(error):
            raise DriverError(
                f"{unit} already holds {engine.ERROR_NAME}, so its accepted reply cannot "
                f"be landed beside it; a unit is exactly one of complete or failed")
        source = attempt.path / REPLY_NAME
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise DriverError(f"cannot read {source} to land it: {exc}") from exc
        _land_test_patches(rundir, unit, attempt, text)
        _write_text(result, text)
    else:
        if _present(result):
            raise DriverError(
                f"{unit} already holds {engine.RESULT_NAME}, so an error cannot be landed "
                f"beside it; a unit is exactly one of complete or failed")
        _write_text(error, reason or "the unit spent its allowances without an answer\n")
    _write_json(rundir / engine.DISPATCH_DIR / unit / LANDED_NAME, {
        "publication": intention,
        "attempt": attempt.name if attempt is not None else None,
        "outcome": (attempt.disposition or {}).get("outcome") if attempt is not None
                   else OPERATOR_FAILED,
        "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    })
    _progress(rundir, f"{unit} landed {intention}")


def _land_test_patches(rundir: Path, unit: str, attempt: Attempt, text: str) -> None:
    """Write the unit's ``test-patches.json`` from the attempt's working copy, where the
    engine says the unit asks for one: a verifier's, on a run with test patches on.

    **Before ``result.json``, because the copy goes once the unit is terminal**: landing is
    the last moment it is sure to exist, and a replay of a landing a kill interrupted finds
    the same copy and writes the same bytes. The engine reads the reply with the stage's own
    parser. **Nothing here can fail the landing**: a patch that cannot be made is a test
    without one, so an extraction that fails is recorded as the reason, and only a fault of
    the volume stops the run, as every write here does.
    """
    token = (attempt.argv or {}).get("token")
    copy = (rundir / "work" / token
            if isinstance(token, str) and _TOKEN_RE.fullmatch(token) else None)
    target = unit_dir(rundir, unit) / engine.TEST_PATCHES_NAME
    try:
        record = engine.test_patches_record(rundir, unit, json.loads(text), copy)
    except (engine.ReviewPanelError, OSError, ValueError, RecursionError) as exc:
        if _is_storage_exception(exc):
            raise StorageFault(target, exc, action="built") from exc
        record = {"unit": unit, "prefix": "", "tests": [],
                  "reason": f"the test patches could not be extracted: {exc}"}
    if record is not None:
        _write_json(target, record)


def unit_resolution(rundir: Path, unit: str) -> dict | None:
    """The operator's decision about this whole unit, or ``None``.

    A record rather than an action, so a kill between deciding and publishing is a
    publication the next adoption pass finishes — the same order every other terminal
    outcome already uses, and the reason a disposition is written before a landing.
    """
    record = _read_json(rundir / engine.DISPATCH_DIR / unit / UNIT_RESOLUTION_NAME)
    if isinstance(record, dict) and record.get("action") == "fail":
        return record
    return None


def replay_publication(rundir: Path, unit: str, grace: float = GRACE_DEFAULT) -> bool:
    """Finish a landing an interruption left half-made. True once the unit is terminal.

    The whole of "a disposition is not a landing", in one place, because two callers need
    it: the adoption pass, and `resolve-unit`, which must not commit a decision over a
    publication that is already half-done.
    """
    if landed(rundir, unit) is not None:
        return True
    # The operator's decision about the unit comes first: it is the one intention that is
    # not any attempt's, and a kill between recording it and publishing the error is what
    # this replay exists to finish.
    decision = unit_resolution(rundir, unit)
    if decision is not None:
        publish(rundir, unit, None, "error",
                f"The operator failed this unit: {decision.get('reason', '')}\n")
        return True
    for attempt in read_attempts(rundir, unit, grace=grace):
        intention = (attempt.disposition or {}).get("intended_publication")
        if intention in ("result", "error"):
            reason = (_exhaustion_reason([a.disposition for a
                                          in read_attempts(rundir, unit, grace=grace)
                                          if a.disposition is not None])
                      if intention == "error" else "")
            publish(rundir, unit, attempt, intention, reason)
            return True
    return False


def _exhaustion_reason(dispositions: Sequence[dict]) -> str:
    lines = ["This unit spent its allowances without an answer the engine accepts.", ""]
    for record in dispositions:
        lines.append(f"{record.get('attempt')}: {record.get('outcome')} — "
                     f"{record.get('reason', '')}".rstrip(" —"))
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# 6. providers — one incident per generation, a pause, a probe, and no fallback
# --------------------------------------------------------------------------- #
# A provider outage looks exactly like a run of bad answers: the supervisor reduces a quota
# refusal to "the reviewer exited 1", so a driver that retries per unit spends every pending
# unit's allowance against an account that is already refusing, and four hundred units land
# as terminal failures. The report then reads as a review that found nothing wrong.
#
# **Incidents are grouped by a generation stamped at spawn, and that is the whole trick.**
# Keying an incident on the first failing attempt groups nothing, because the attempts that
# matter were launched BEFORE anyone knew of the outage and had no incident to belong to. A
# generation is recorded in every attempt's `argv.json` when it is launched, so every
# attempt in flight when an outage begins carries the same one and is the same incident by
# construction — including the ones that report minutes later.
GENERATIONS_PREFIX = "generations-"
# Two unexplained terminal failures in one generation, on one lane, pause the provider. Two
# failures that say nothing are far likelier to be an outage than two bad answers.
UNEXPLAINED_PAUSES_AT = 2
# Probes that completed and said nothing either way. After this many, the run stops rather
# than probing an account that never answers the question.
UNINFORMATIVE_PROBES_ALLOWED = 3
PROBE_BACKOFF_DEFAULT = 60.0

_PROBE_INFORMATIVE = frozenset({ACCEPTED, REFUSED, NO_REPLY})
_PROBE_UNINFORMATIVE = frozenset({WORKER_FAILED, INFRASTRUCTURE, LAUNCH_FAILED})


@dataclass(frozen=True)
class ProviderState:
    """One account's breaker, derived by replaying the dispositions on disk.

    ``breaker.json`` would be a cache and the dispositions the authority; there is no cache,
    because the only thing a cache buys here is a crash between committing a
    ``provider-unavailable`` and updating it — which resumes straight back into the outage.
    """

    account: str
    generation: int
    paused: str                 # why, or "" while the provider is working
    drain: str                  # why the run must stop, or ""
    close_generation: bool      # a probe got a real answer: this incident is over
    probe_in_flight: bool
    probe_unaccountable: bool   # a probe nobody can account for blocks any replacement
    uninformative_probes: int
    last_probe_at: float
    evidence: Path | None = None  # the latest attempt behind the pause, for its log


def provider_state(account: str, generation: int,
                   attempts: Sequence[Attempt]) -> ProviderState:
    """The breaker for one account, from every attempt ever launched against it.

    Only attempts launched **at the current generation** decide anything. A failure carrying
    an older one belongs to an incident a successful probe already closed, and reading it as
    a recurrence would re-pause a provider that has since recovered — which is the whole
    reason the count of unexplained failures is keyed to the generation as well.
    """
    current = [attempt for attempt in attempts
               if _generation_of(attempt) == generation]
    probes = [attempt for attempt in current if (attempt.argv or {}).get("probe")]
    ordinary = [attempt for attempt in current if not (attempt.argv or {}).get("probe")]

    def outcome(attempt: Attempt) -> str | None:
        return (attempt.disposition or {}).get("outcome")

    informative = [a for a in probes if outcome(a) in _PROBE_INFORMATIVE]
    uninformative = [a for a in probes if outcome(a) in _PROBE_UNINFORMATIVE]
    probe_refused = [a for a in probes if outcome(a) == PROVIDER_UNAVAILABLE]
    in_flight = any(a.disposition is None and a.state in (RUNNING, DECIDED) for a in probes)
    unaccountable = any(a.state in (UNCERTAIN, ORPHAN_CLAIM) for a in probes)
    last_probe = max((float((a.argv or {}).get("spawn_time") or 0.0) for a in probes),
                     default=0.0)
    common = dict(account=account, generation=generation, probe_in_flight=in_flight,
                  probe_unaccountable=unaccountable,
                  uninformative_probes=len(uninformative), last_probe_at=last_probe)

    # **A probe that got a real answer ends the incident, and is asked first.** Earlier
    # probes of the same generation may have said nothing at all, and a count of those
    # deciding anything after the provider has answered would stop a run that had just
    # recovered.
    if informative:
        return ProviderState(paused="", drain="", close_generation=True, **common)

    unavailable = [a for a in ordinary if outcome(a) == PROVIDER_UNAVAILABLE]
    unexplained: dict[str, list[Attempt]] = {}
    for attempt in current:
        if (attempt.disposition or {}).get("unexplained"):
            lane = str((attempt.argv or {}).get("lane"))
            unexplained.setdefault(lane, []).append(attempt)

    drain = ""
    if probe_refused:
        # The probe is the question "has it recovered?", and this is the provider answering
        # no. Not a failure — the run exits resumable and an operator starts it again later.
        drain = ("the probe found this provider still unavailable, so there is nothing to "
                 "wait for in this run")
    elif unavailable and generation > 0:
        drain = (f"this provider failed again after it recovered once "
                 f"(generation {generation}), which is a recurrence rather than one outage")
    elif len(uninformative) >= UNINFORMATIVE_PROBES_ALLOWED:
        drain = (f"{len(uninformative)} probes completed without saying whether this "
                 f"provider works")

    paused, behind = "", []
    if unavailable:
        paused = (f"{len(unavailable)} attempt(s) launched in generation {generation} "
                  f"reported this provider unavailable")
        behind = unavailable
    else:
        for lane in sorted(unexplained):
            if len(unexplained[lane]) >= UNEXPLAINED_PAUSES_AT:
                paused = (f"{len(unexplained[lane])} terminal failures on lane {lane} in "
                          f"generation {generation} explained nothing")
                behind = unexplained[lane]
                break
    evidence = max(behind, key=lambda a: float((a.argv or {}).get("spawn_time") or 0.0),
                   default=None)
    return ProviderState(paused=paused, drain=drain, close_generation=False,
                         evidence=evidence.path if evidence is not None else None, **common)


def _generation_of(attempt: Attempt) -> int:
    raw = (attempt.argv or {}).get("generation")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else -1


# --------------------------------------------------------------------------- #
# 6.1 a silent lane — a command that fails on every unit, paused and charged nothing
# --------------------------------------------------------------------------- #
# **A `no-reply` charges only once its lane, mode and reply generation has had a unit's
# answer accepted.** Before that, nothing shows the command works, so the charge may be the
# command's, and an error it spent would be terminal before anyone could tell: no
# error is ever written on such a charge. A generation a silent pause ended stays uncharged
# for good, even if a worker launched into it answers late. Only units count: a smoke that
# passed was answering its own question, not a unit's.
#
# A lane and mode with no answer that ends this many attempts with no closing object — on
# one unit and its retry, or on several — is failing on every unit: the command is at
# fault, and the run pauses. That bounds the retries the rule above leaves free.
NO_REPLY_PAUSES_AT = 2
# Per lane and mode, the generation a resume over that pause opens, recorded as
# `{"closed": n}` and stamped into each attempt at spawn as `reply_generation`. Without it the
# old results pause a corrected command again before anything launches. Apart from the
# provider's generations on purpose: a command an operator fixed is not a provider that
# recovered, and advancing the account would read its next outage as a recurrence.
REPLY_GENERATIONS_PREFIX = "reply-generations-"


def _mode_of(attempt: Attempt) -> str:
    """The mode an attempt was launched in: the `mode` recorded at spawn, or, when that key is
    absent or invalid, the mode its kind implies."""
    argv = attempt.argv or {}
    if argv.get("mode") in MODES:
        return str(argv["mode"])
    return WRITE_CAPABLE if argv.get("kind") in WRITE_CAPABLE_KINDS else READ_ONLY


def _reply_generation_of(attempt: Attempt) -> int:
    # Absent is 0, the generation every run starts in, before any is closed.
    raw = (attempt.argv or {}).get("reply_generation")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else 0


def _reply_key(attempt: Attempt) -> tuple[str, str, int]:
    """The lane, mode and reply generation an attempt was launched into."""
    return (str((attempt.argv or {}).get("lane")), _mode_of(attempt),
            _reply_generation_of(attempt))


def silent_lanes(judged: Sequence[tuple[Attempt, str | None]]
                 ) -> dict[tuple[str, str, int], list[Attempt]]:
    """Each lane, mode and reply generation whose command is failing on every unit, with
    the ``no-reply`` attempts behind it, from units' attempts and their outcomes.

    **Counted over the whole generation, in no order.** An answer accepted in the same
    generation before the pause is committed shows the command works, so that generation is
    not silent; the order the outcomes arrived in is not on disk, and a rule that needed it
    would not replay. **A generation the pause closed stays uncharged for good**, even if a
    worker launched into it answers late (`Run.charges_no_reply`): charging it would turn
    the paused attempts into the errors the pause exists to prevent.
    """
    replies: dict[tuple[str, str, int], list[Attempt]] = {}
    answered: set[tuple[str, str, int]] = set()
    for attempt, outcome in judged:
        key = _reply_key(attempt)
        if outcome == ACCEPTED:
            answered.add(key)
        elif outcome == NO_REPLY:
            replies.setdefault(key, []).append(attempt)
    return {key: found for key, found in replies.items()
            if key not in answered and len(found) >= NO_REPLY_PAUSES_AT}


def probe_due(state: ProviderState, now: float, backoff: float) -> bool:
    """Whether a paused provider may be probed right now.

    **One probe at a time, and an unaccountable one blocks any replacement.** A probe whose
    outcome nobody can prove may still be running, and a second one started beside it is
    exactly the thing the whole attempt protocol refuses to do anywhere else. It also does
    not count toward the three, because it never finished.
    """
    return bool(state.paused) and not state.drain and not state.probe_in_flight \
        and not state.probe_unaccountable \
        and state.uninformative_probes < UNINFORMATIVE_PROBES_ALLOWED \
        and now >= state.last_probe_at + backoff


# --------------------------------------------------------------------------- #
# 6.4 dispatch.json — configured always, executed where there is anything to say
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class LaneExecution:
    """What one lane actually did, derived from its attempts.

    ``prepared`` and ``executed`` are two different facts and the record keeps them apart: a
    spawn writes its ``argv.json`` before it launches, so a launch that raised leaves a full
    spawn record behind and nothing ever ran. Counting those as executions is how a lane
    whose supervisor never started once reads as a lane that worked.

    ``unknown`` is the third: an attempt prepared, never shown to have started, and never
    shown not to have. A kill between the spawn record and the launch leaves exactly that,
    and so does an operator failing an attempt whose supervisor never printed a status.
    The provenance reports only **proven** execution, so what cannot be proved is counted as itself rather
    than rounded up into work the run can claim it did.
    """

    prepared: int
    executed: int
    unknown: int
    landed: int
    modes: frozenset


def executed_provenance(run: "Run",
                        units: Sequence[dict] | None = None) -> dict[str, LaneExecution]:
    """Per lane, what executed — counted from the attempts and from nothing else; of
    ``units`` where given, else of every unit the run lists.

    **Proven execution, not a prepared launch, and a landed result, not a published
    error.** An attempt is an execution unless its own disposition says the supervisor could
    not be started; a unit landed on this lane only where what it published is a result. A
    unit whose every attempt failed publishes ``error.txt``, which names the attempt that
    produced it — read as a landing it would raise the rung, and the report would claim an
    independence no answer in it came from.
    """
    prepared = {lane: 0 for lane in run.lanes}
    executed = {lane: 0 for lane in run.lanes}
    unknown = {lane: 0 for lane in run.lanes}
    landings = {lane: 0 for lane in run.lanes}
    modes: dict[str, set] = {lane: set() for lane in run.lanes}
    for unit in (run.units() if units is None else units):
        lane = unit.get("lane")
        if lane not in prepared:
            continue
        record = landed(run.rundir, unit["id"]) or {}
        answered = record.get("attempt") if record.get("publication") == "result" else None
        for attempt in run.attempts(unit["id"]):
            if attempt.argv is None:
                continue
            prepared[lane] += 1
            disposition = attempt.disposition or {}
            if (disposition.get("launched") is False
                    or disposition.get("outcome") == LAUNCH_FAILED):
                continue
            # **What proves an execution is the supervisor's own record, or an outcome read
            # out of one.** Everything else is a launch this program asked for and cannot
            # show happened — and the difference is visible: kill a driver between the spawn
            # record and the launch, fail the attempt, and counting it as an execution has
            # the run report a supervisor that started nothing as one that ran.
            if attempt.status is None and disposition.get("outcome") not in _FROM_A_STATUS:
                unknown[lane] += 1
                continue
            executed[lane] += 1
            modes[lane].add(_mode_of(attempt))
            if attempt.name == answered:
                landings[lane] += 1
    return {lane: LaneExecution(prepared=prepared[lane], executed=executed[lane],
                                unknown=unknown[lane], landed=landings[lane],
                                modes=frozenset(modes[lane]))
            for lane in run.lanes}


def _derived_rung(lanes: dict[str, LaneSpec],
                  executed: dict[str, LaneExecution] | None,
                  described: dict[str, dict]) -> str:
    """The rung, as **the lowest any landed unit ran at** — or a refusal where there is no
    rung to name.

    Configured is the ceiling and what landed is the floor: a run whose second lane never
    landed a unit did not get two of anything, whatever it was set up to do, and the report
    would otherwise claim an independence the run did not have.

    **A lane that landed nothing ends the run rather than lowering it.** Rule 3 is that a
    finding goes to a unit that did not raise it, and a lane that answered nothing checked
    nothing it was given. There is no status on the page that survives that, so the engine
    accepts no rung for it and this refuses rather than naming one. By the time a record is
    written the run has usually been stopped already — :meth:`Run.refuse_a_stranded_lane`
    asks the same question at each round boundary — and this is the backstop for the callers
    that reach here by another path.
    """
    if executed is None:
        return _rung_of([lanes[lane] for lane in sorted(lanes)])
    working = [lane for lane, record in executed.items() if record.landed]
    if len(working) < 2:
        raise DriverError(no_landing_refusal(
            [lane for lane in sorted(lanes) if lane not in working], described))
    return _rung_of([lanes[lane] for lane in sorted(working)])


def _rung_of(specs: Sequence[LaneSpec]) -> str:
    """Two runtimes, told apart by whether their models differ; else two models on one
    runtime; else one model in two contexts.

    Two runtimes can run one model — two backends can point both at it — and that is two
    sessions of one model, never two models. Models are compared as written.

    Two models on one runtime are claimed only where every command put the model in its
    argv through ``⟪model⟫``. The configuration is refused without it before anything is
    planned, and this refuses again rather than name a rung for lanes built some other way.
    """
    if len({spec.runtime for spec in specs}) > 1:
        if len({spec.model for spec in specs}) == 1:
            return engine.RUNG_TWO_RUNTIMES_ONE_MODEL
        return engine.RUNG_TWO_RUNTIMES
    if len({spec.model for spec in specs}) > 1:
        _refuse_two_models_the_commands_do_not_carry(dict(enumerate(specs)))
        return engine.RUNG_TWO_MODELS
    return engine.RUNG_ONE_RUNTIME


# --------------------------------------------------------------------------- #
# 7.3 the snapshot — evidence only while it is unchanged
# --------------------------------------------------------------------------- #
SNAPSHOT_DIR = "snapshot"
INVENTORY_NAME = "inventory.json"
_DIGEST_CHUNK = 1 << 20


def _digest(path: Path) -> str | None:
    """The file's SHA-256, or ``None`` where the file is no longer there. The engine
    measured the snapshot with the same algorithm over the same bytes, which is what makes
    the two comparable at all.

    **A read the host refused raises rather than answering.** A digest nobody could take is
    not a digest that differs: answered as a failed comparison it tells an operator their
    completed run is unusable and to plan a new one, over a fault that a resume would step
    straight past.
    """
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while chunk := fh.read(_DIGEST_CHUNK):
                digest.update(chunk)
    except OSError as exc:
        if _absent(exc):
            return None
        raise _refused(path, exc) from exc
    return digest.hexdigest()


def _recorded(name: str) -> str:
    """A path spelled the way ``inventory.json`` spells it. The engine escapes a lone
    surrogate before writing a name into a record, because no UTF-8 write takes one; a
    walked name has to be escaped the same way or a file with an undecodable name reads as
    one that was added."""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


def snapshot_files(snapshot: Path) -> dict[str, Path]:
    """Every entry under the snapshot a verification has to account for, keyed by its
    recorded relative path: the regular files, **every symlink, and every junction**.

    A link is followed for neither the walk nor the digest. The snapshot is a copy of
    inventoried regular files, so a link inside it arrived afterwards — and it changes what
    the tree imports and what a build does while every measured file still hashes exactly as
    it was measured. Skipped, it is invisible to the one check whose job is to notice that.
    Kept here, it is an addition, or at a measured path a file that was replaced by one.

    **A junction is a link that reads as a directory**, so it is kept for exactly the same
    reason and by the same rule: passed over as an ordinary directory it is invisible here,
    and a measured directory replaced by one pointing at identical files outside the
    snapshot verifies clean while every reader reads a tree nobody measured.

    **Nothing here may be skipped, because this set IS the guarantee that the tree the
    readers were measured against is the tree that is there.** A walk that passed over a
    directory it could not list would report every measured file under it as deleted — the
    right direction for the wrong reason, telling an operator to throw away a run over a
    permission — while an *added* file in that same directory is reported as nothing at all,
    which is the whole defect this check exists to catch. So a directory that will not list
    and an entry that will not describe itself both stop the run where it stands, resumably,
    with the path named.
    """
    found: dict[str, Path] = {}
    for path, info in _walk_tree(snapshot):
        mode = info.st_mode
        if stat.S_ISDIR(mode) and not _is_junction(info):
            continue
        if not (stat.S_ISLNK(mode) or stat.S_ISREG(mode) or _is_junction(info)):
            # A device node, a socket or a fifo. `plan` copies regular files and nothing
            # else, so one of these arrived afterwards and IS a change to the snapshot.
            # Named as a refusal rather than recorded as a file, because the digest below
            # would open it and a reader waiting on a fifo never returns.
            raise DriverError(
                f"{path} is under the snapshot and is neither a file, a link nor a "
                f"directory, so it arrived after the tree was measured; plan a new run")
        found[_recorded(path.relative_to(snapshot).as_posix())] = path
    return found


# Claude Code's Bash sandbox protects these names in its working directory by mounting an
# empty, read-only file over each one that is missing. A worker whose working directory is
# the snapshot therefore leaves them behind, at its top and under `.claude/`. Only an empty
# regular file under one of these exact paths and absent from the inventory is passed over;
# any content, any other name or any other place is still a change to the snapshot.
SANDBOX_PLACEHOLDERS = frozenset({
    ".bash_profile", ".bashrc", ".gitconfig", ".gitmodules", ".idea", ".mcp.json",
    ".profile", ".ripgreprc", ".vscode", ".zprofile", ".zshrc",
    *(f".claude/{name}" for name in (
        "agents", "commands", "hooks", "launch.json", "loop.md", "output-styles",
        "routines", "scheduled_tasks.json", "settings.json", "settings.local.json",
        "skills", "workflows",
        # The sandbox's own write record: an empty directory, which the walk passes over
        # like every directory, or this empty file. Nothing under it is ever expected.
        ".cc-writes"))})


def _is_sandbox_placeholder(rel: str, path: Path) -> bool:
    """Whether ``rel`` is an empty file Claude Code's sandbox left in the snapshot."""
    if rel not in SANDBOX_PLACEHOLDERS:
        return False
    info = _stat_or_absent(path, follow_links=False)
    return info is not None and stat.S_ISREG(info.st_mode) and info.st_size == 0


def verify_snapshot(rundir: Path) -> list[str]:
    """What has changed under ``snapshot/`` since ``plan`` measured it, as prose lines.

    **The file set as well as the digests.** A modified file changes what a citation points
    at; an added one changes what a build does, and no digest anywhere would notice it. A
    deleted one takes a reader's subject away. All three are the same defect — the readers
    were measured against a tree that is no longer the tree — so all three are reported.
    """
    inventory = _read_json(rundir / INVENTORY_NAME)
    if not isinstance(inventory, dict) or not isinstance(inventory.get("files"), list):
        return [f"{rundir / INVENTORY_NAME} is not the engine's inventory, so the snapshot "
                f"cannot be checked against what was measured"]
    # ``context`` is what the snapshot carries for a build and nobody reads; it is checked
    # like the rest, because a rewritten lockfile changes what every later build installs.
    context = inventory.get("context", [])
    expected = {str(entry.get("path")): str(entry.get("sha256"))
                for entry in [*inventory["files"], *(context if isinstance(context, list) else [])]
                if isinstance(entry, dict)}
    present = snapshot_files(rundir / SNAPSHOT_DIR)
    problems = []
    for rel in sorted(set(expected) - set(present)):
        problems.append(f"{rel} is gone from the snapshot")
    for rel in sorted(set(present) - set(expected)):
        if _is_sandbox_placeholder(rel, present[rel]):
            continue
        problems.append(f"{rel} was added to the snapshot and was never measured")
    for rel in sorted(set(expected) & set(present)):
        # Asked of the link itself and with a refusal available. A path this cannot describe
        # is not a path that is no link: answered False, a measured file replaced by a
        # symlink to an identical copy outside the snapshot digests clean and verifies.
        info = _stat_or_absent(present[rel], follow_links=False)
        if info is None:
            problems.append(f"{rel} is gone from the snapshot")
            continue
        if stat.S_ISLNK(info.st_mode) or _is_junction(info):
            # Never followed. A digest taken through the link would be the target's, so a
            # measured file replaced by a link to an identical copy elsewhere would verify
            # while every reader was reading a file outside the snapshot. A junction is
            # named as one because it is the shape an operator has to go and look at: it
            # reads as a directory everywhere else, so "symlink" would send them looking
            # for something they will not find.
            kind = "junction" if _is_junction(info) else "symlink"
            problems.append(f"{rel} was replaced by a {kind} after it was measured")
            continue
        found = _digest(present[rel])
        if found is None:
            problems.append(f"{rel} is gone from the snapshot")
        elif found != expected[rel]:
            problems.append(f"{rel} was rewritten after it was measured")
    return problems


def harden_snapshot(snapshot: Path) -> None:
    """Take write permission off every file and every directory of the snapshot.

    **What this guarantees is not the same on every platform, and the difference is stated
    rather than papered over.** On POSIX a directory without its write bit accepts no new
    entry and gives none up, so nothing can be added, removed or rewritten. On Windows
    ``os.chmod`` sets one attribute — read-only — which stops a file being rewritten or
    deleted and does **not** stop a file being created in a directory. That is exactly why
    :func:`verify_snapshot` checks the file set and not only the digests: the check is what
    holds everywhere, and the permissions are what makes the mistake hard to make.

    Files first and directories after, because a directory that has lost its write bit is
    one whose files can no longer be chmod'd on POSIX.

    A run directory hardened this way is not removable with an ordinary recursive delete on
    POSIX until write permission is restored, which is the cost of the guarantee and is paid
    once, by whoever throws the run away — :func:`remove_tree` is how this program does it.

    **Every skip here is deliberate and none of them authorizes anything**, because this
    call produces no fact: a path it could not describe or could not chmod is left writable,
    and what a reader is measured against is decided by :func:`verify_snapshot`, which reads
    the same tree with no tolerance at all. Hardening makes the mistake hard to make; the
    verification is what makes it impossible to miss.
    """
    directories: list[Path] = []
    stack = [snapshot]
    while stack:
        path = stack.pop()
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        # **Neither kind of link is followed, and a junction is why the walk is written out
        # rather than handed to `rglob`.** `rglob` leaves a symlinked directory alone and
        # descends a junction, which reads as an ordinary directory to every test it makes —
        # so a junction under the snapshot would have this program take write permission off
        # files that are somebody else's, outside the run entirely.
        if stat.S_ISLNK(info.st_mode) or _is_junction(info):
            continue
        if stat.S_ISDIR(info.st_mode):
            directories.append(path)
            try:
                stack.extend(path / name for name in os.listdir(path))
            except OSError:
                pass
            continue
        with contextlib.suppress(OSError):
            os.chmod(path, info.st_mode & ~0o222)
    for path in sorted(directories, reverse=True):
        try:
            mode = os.stat(path, follow_symlinks=False).st_mode
        except OSError:
            continue
        with contextlib.suppress(OSError):
            os.chmod(path, mode & ~0o222)


# --------------------------------------------------------------------------- #
# 7.4 disk headroom — stop claiming, never fail a unit for the volume
# --------------------------------------------------------------------------- #
# A copy of the snapshot is what a write-capable unit runs in, and a build inside it grows.
# Both numbers are defaults a caller can move; neither is a measurement of any particular
# project, and a build that needs more than the margin fails inside its own copy, where it
# is the unit's answer rather than the run's.
DISK_FLOOR_DEFAULT = 256 << 20
BUILD_MARGIN_DEFAULT = 256 << 20


def tree_bytes(root: Path) -> int:
    """How much of the volume a directory holds, as the sum of its regular files' sizes.
    Links are counted as nothing rather than followed, so a link out of the tree cannot make
    the answer arbitrary. An entry the host will not describe, and a directory it will not
    list, are both passed over rather than raising: this is arithmetic for a cap and a
    reservation, the error is always an under-count, and an under-count keeps a copy the run
    would otherwise drop. Nothing here is ever read as a statement about a unit."""
    total = 0
    for path in root.rglob("*"):
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total


def free_bytes(path: Path) -> int | None:
    """Free space on the volume holding ``path``, or ``None`` where it cannot be asked.

    ``None`` is not zero and is never treated as a reason to stop: a host that will not
    answer the question has not said the disk is full, and refusing to claim on it would
    stop every write-capable unit of the run for a missing answer.
    """
    try:
        return shutil.disk_usage(path).free
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# 10. worker-visible paths — opaque, input and working directory both
# --------------------------------------------------------------------------- #
# A token is 16 hex characters. Recognized by shape wherever a directory has to be judged
# without a record beside it, so nothing this program did not name can be swept up.
_TOKEN_RE = re.compile(r"[0-9a-f]{16}")


def _new_token() -> str:
    return secrets.token_hex(8)


def _spawn_refused(path: Path, exc: OSError, action: str, message: str) -> DriverError:
    """What a write that a spawn makes BEFORE its claim raises when the host refuses it.

    Two answers, the same two the working-copy preparation gives: the volume's failure is
    a resumable stop that names the path, and everything else is a refusal. Every write a
    spawn makes before claiming an attempt — the token directory, the unit's dispatch
    directory, the claim itself — is one an operator fixes by freeing space and running the
    same command again, and a full disk raised as a plain refusal exits 2, which reads as
    "do not retry", over exactly that failure. Raised bare it is a traceback, which reads as
    a defect in this program.
    """
    if _is_storage_exception(exc):
        return StorageFault(path, exc, action=action)
    return DriverError(message)


def reserve_token(rundir: Path) -> str:
    """A token no other attempt can be given, reserved by creating its input directory.

    Sixteen hex characters from ``secrets`` collide with a probability nobody would meet,
    and "nobody would meet it" is not the same claim as "it cannot happen" — two attempts
    sharing a token share a working directory, and one would then be answering out of the
    other's tree. The exclusive create costs one syscall and turns the improbable into the
    impossible, which is cheaper than the sentence explaining why the risk was accepted.
    """
    base = rundir / "in"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _spawn_refused(base, exc, "created", f"cannot create {base}: {exc}") from exc
    for _ in range(64):
        token = _new_token()
        try:
            (base / token).mkdir()
        except FileExistsError:
            continue
        except OSError as exc:
            raise _spawn_refused(
                base / token, exc, "reserved",
                f"cannot reserve a worker directory in {base}: {exc}") from exc
        return token
    raise DriverError(  # pragma: no cover - 64 collisions in a row is not reachable
        f"cannot find an unused worker token under {base}")


def _make_writable(root: Path) -> None:
    """Restore user write on a copied tree, files and directories both.

    The snapshot a copy comes from is read-only, and a reproduction has to be able to
    rewrite a file. Executable bits are preserved: a copy whose scripts stopped being
    executable would fail a build for a reason that has nothing to do with the code.

    **A restoration that did not happen fails the preparation.** Suppressed, this
    returns success over a copy that is still read-only: the worker then cannot write its
    own fixtures, and that failure is charged to it as its behavior — the unit answers for
    something this program failed to do. Only a path that vanished under the walk is passed
    over, because there is nothing there left to restore.

    The walk is the same rule: a directory that will not list leaves its whole subtree
    read-only, and skipping it would return success over exactly the copy this is for.
    """
    try:
        top = os.stat(root, follow_symlinks=False)
    except OSError as exc:
        raise _refused(root, exc, action="examined") from exc
    for path, info in [(root, top), *_walk_tree(root)]:
        # A link of either kind is left exactly as it is: a chmod through one lands on
        # whatever it points at, which is not this copy and not this program's to change.
        if stat.S_ISLNK(info.st_mode) or _is_junction(info):
            continue
        try:
            os.chmod(path, info.st_mode | stat.S_IWUSR)
        except OSError as exc:
            if _absent(exc):
                continue
            raise _refused(path, exc, action="made writable") from exc


def prepare_worker_paths(rundir: Path, unit: dict,
                         token: str, writes: bool | None = None) -> tuple[Path, Path, Path]:
    """The opaque input directory and working directory for one attempt.

    **Every path a worker is given is opaque, not just its payload.** A verification unit
    is named for the area and the lane that *raised* its candidates, so handing a worker
    ``dispatch/verify-area-01-A/a0/copy`` as its working directory tells it exactly what the
    payload is built to withhold. A token names both, and the token-to-unit mapping stays
    on this side of the line.

    Read-only units keep the snapshot as their working directory, which names nothing.

    **The place the reply is collected is opaque as well**, and that is not a detail: an
    adapter whose runtime writes its own answer file has to be told where to put it, and
    the attempt directory is exactly the name this rule exists to withhold.
    """
    source = rundir / engine.UNITS_DIR / unit["id"]
    inbox = rundir / "in" / token
    inbox.mkdir(parents=True, exist_ok=True)
    outbox = rundir / "out" / token
    outbox.mkdir(parents=True, exist_ok=True)
    for name in (engine.PAYLOAD_NAME, engine.SCHEMA_NAME):
        try:
            shutil.copyfile(source / name, inbox / name)
        except OSError as exc:
            # **A required input that did not arrive stops the preparation.** Both files are
            # the worker's whole task — the brief and the shape of the answer — and a copy
            # that failed leaves the inbox empty or half written while every small record
            # around it succeeds. The worker then launches with no instructions, and the
            # missing or malformed answer it gives spends the unit's allowances: the unit is
            # charged for a file this program failed to put there. A storage fault pauses
            # the run instead of refusing it, because the next write is against the same
            # volume and there is nothing here for an operator to resolve.
            if _is_storage_exception(exc):
                raise StorageFault(inbox / name, exc) from exc
            raise
    if engine.read_execution_off(rundir):
        with open(inbox / engine.PAYLOAD_NAME, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(EXECUTION_OFF_NOTE)
    if writes is None:
        writes = unit.get("kind") in WRITE_CAPABLE_KINDS
    if writes:
        work = rundir / "work" / token
        # Read as "no copy yet", a refusal here would copy a whole snapshot over a copy a
        # worker may already be running in, so the question is asked with a refusal
        # available and an unexaminable path pauses the run instead.
        if not _present(work):
            work.parent.mkdir(parents=True, exist_ok=True)
            # The copy comes from the hardened snapshot and `copytree` carries those
            # modes over, so between these two statements the tree is read-only. A process
            # that dies in that window leaves one behind, which is why every sweep that
            # removes a worker's copy goes through `remove_tree` and never a plain
            # `ignore_errors` delete: the latter cannot take a read-only tree away on any
            # platform and gives up silently, so the copies accumulate for the life of the
            # volume and the retention cap bounds nothing.
            shutil.copytree(rundir / "snapshot", work, symlinks=True)
            _make_writable(work)
        return inbox, outbox, work
    return inbox, outbox, rundir / "snapshot"


def _index(rundir: Path, token: str, unit: str, attempt: str) -> None:
    """Record which unit a token belongs to. Driver-private, and the only thing that can
    map a worker's opaque directory back to the unit it answered."""
    path = rundir / engine.DISPATCH_DIR / "index.json"
    current = _read_json(path)
    table = current if isinstance(current, dict) else {}
    table[token] = {"unit": unit, "attempt": attempt}
    _write_json(path, table)


def _release_worker_paths(rundir: Path, attempt: Attempt, *, landed: bool = False) -> None:
    """Remove one attempt's worker-visible directories.

    **Deletion needs two facts, not one: the unit is terminal, and that attempt's execution
    has ended** — a complete status record, or an operator's attestation. The supervisor
    deliberately detaches its worker, so a copy removed on terminality alone is a working
    directory taken out from under a process that is still running in it. A copy this
    cannot prove is finished with is kept, to the end of the run, and named in ``status``.
    """
    argv = attempt.argv or {}
    token = argv.get("token")
    if not isinstance(token, str) or not token:
        return
    # `out/<token>/` is deliberately NOT here. It holds the worker's own narrative, which
    # is what a human reads when a unit failed, and it is a text file rather than a tree.
    #
    # Both removals are best effort and neither produces a fact: a tree the host would not
    # give up stays on disk, costs the volume its bytes, and is named by the reclamation
    # sweep on a later pass. What may never be tolerated is the DECISION above — whether
    # this copy is evidence — and that one is read with a refusal available.
    remove_tree(rundir / "in" / token, rundir)
    # Only the attempt that LANDED the unit's answer, which is what the retention rule is
    # about: a refused reply is not a verdict this run holds, and keeping every refused
    # attempt's copy would keep a whole snapshot per attempt for evidence nothing cites.
    if landed and keeps_evidence(attempt):
        # **A copy whose landed verdict names a run that was actually performed is kept
        # whole**, because the copy IS the archive: a verdict says `bash reproduce.sh` and
        # does not name the fixture that script reads, so there is no partial archive to
        # keep instead. What bounds it is the retention cap, which drops copies
        # highest-severity-last and names every one it drops — never this path, which would
        # be deleting evidence the moment its unit finished.
        return
    remove_tree(rundir / "work" / token, rundir)


def keeps_evidence(attempt: Attempt) -> bool:
    """Whether this attempt's landed reply names a run that was actually executed.

    Read from the reply the attempt landed, because that is where the claim is: a verdict's
    evidence declares `run_kind`, and a capability probe's build and test attempts declare
    an exit status. **A reply that is not JSON keeps its copy**, and that asymmetry is
    deliberate: the cost of keeping a copy nobody needed is disk, and the cost of the other
    mistake is a reproduction nobody can run again. A reply the host refused to read is not
    that case and never reaches here — it stops the run instead, because deciding a deletion
    from it would be exactly the mistake this asymmetry is guarding against.
    """
    reply = attempt.path / REPLY_NAME
    # Asked with a refusal available, which is what makes the sentence above true. A reply
    # the host will not describe, answered "not there", returns False without the read below
    # ever happening — and False here DELETES the working copy the verdict reproduces from.
    if not _present(reply):
        return False
    obj = _read_json(reply)
    if obj is None:
        return True
    if not isinstance(obj, dict):
        return False
    for verdict in obj.get("verdicts", []) if isinstance(obj.get("verdicts"), list) else []:
        evidence = verdict.get("evidence") if isinstance(verdict, dict) else None
        if isinstance(evidence, dict) and evidence.get(engine.RUN_KIND_KEY) == "executed":
            return True
    for name in engine.PROBE_ATTEMPTS:
        ran = obj.get(name)
        if isinstance(ran, dict) and ran.get("exit_status") is not None:
            return True
    return False


# Windows' CREATE_NEW_PROCESS_GROUP. Spelled as the number because the name exists only on
# Windows Pythons, and this module is imported on every platform.
_NEW_PROCESS_GROUP = 0x00000200


def _encodable(text: str) -> bool:
    """Whether ``text`` survives the encoding a child's environment is passed in."""
    try:
        os.fsencode(text)
    except UnicodeEncodeError:
        return False
    return True


def _own_process_group() -> dict:
    """The Popen keywords that put a supervisor in a process group of its own.

    The point is the same on both platforms and the spelling differs. `start_new_session`
    is POSIX-only, and on Windows the supervisor otherwise shares the console's group -- so a
    Ctrl-C meant as a drain reached every supervisor, killed every in-flight worker, and
    charged each a worker failure, against the promise that what is running finishes. The
    stop request this program honors is the drain FILE, which works everywhere; a console
    signal is never how a worker is told anything.
    """
    if os.name == "posix":
        return {"start_new_session": True}
    if os.name == "nt":
        return {"creationflags": _NEW_PROCESS_GROUP}
    return {}


def _execution_ended(attempt: Attempt) -> bool:
    """Whether this attempt's worker can no longer be running.

    **One predicate, used by everything that asks the question** — the capacity reservation,
    the run-wide `writers` limit and the copy cleanup — because two spellings of it can
    disagree: a lane stays reserved for an operator-failed attempt that a late status has
    since proved finished, while the count of running writers ignores that same attempt and
    lets a second write-capable worker start beside one that might still be live.

    A complete status record is this program's definition of an execution that ended, and
    an operator's attestation is the other. A launch that raised never started anything.
    """
    if attempt.status is not None:
        return True
    for record in (attempt.resolution or {}, attempt.disposition or {}):
        if record.get("stopped_confirmed"):
            return True
    disposition = attempt.disposition or {}
    # `launched: False` is what the spawn writes when the launch itself raised, whatever
    # that raising is adjudicated as; the outcome covers a record written before that field
    # existed.
    if disposition.get("launched") is False or disposition.get("outcome") == LAUNCH_FAILED:
        return True
    return False


def _reserves_capacity(attempt: Attempt) -> bool:
    """Whether this attempt still holds its slot. The same question as :func:`_execution_ended`,
    asked the other way round, so the two can never answer differently."""
    return not _execution_ended(attempt)


# --------------------------------------------------------------------------- #
# 5.4 copies — the copy IS the archive, and a protected one is not ours to remove
# --------------------------------------------------------------------------- #
# What the run keeps of the copies whose verdicts name a run that was performed. Zero means
# unbounded. A copy is a whole snapshot, so a long run with many reproductions would
# otherwise keep one tree per landed verdict for as long as the run directory exists.
KEEP_REPRO_BYTES_DEFAULT = 4 << 30
# Where the run says what it kept, what it could not remove, and what the cap cost. The
# dropped list is appended to and never rewritten: it is the record of a deletion, and a
# reader asking why a reproduction is missing has nowhere else to look.
COPIES_RECORD_NAME = "copies.json"
# A copy the run cannot rank — a capability probe's, or a verification unit whose
# candidates the route record no longer names. It sorts below every severity, so the cap
# takes it first: what the rule protects is the evidence a defect cites, and an unranked
# copy is cited by no defect entry.
UNRANKED = len(engine.SEVERITIES)


@dataclass(frozen=True)
class Copy:
    """One attempt's working directory, as the retention rule sees it."""

    unit: str
    attempt: str
    token: str
    path: Path
    bytes: int
    rank: int
    protected: bool

    @property
    def severity(self) -> str:
        return engine.SEVERITIES[self.rank] if self.rank < UNRANKED else "unranked"

    def named(self) -> dict:
        return {"unit": self.unit, "attempt": self.attempt,
                "token": self.token, "bytes": self.bytes, "severity": self.severity}


def _most_severe_rank(levels: Sequence[str]) -> int:
    ranked = [engine.SEVERITIES.index(level) for level in levels
              if level in engine.SEVERITIES]
    return min(ranked) if ranked else UNRANKED


# --------------------------------------------------------------------------- #
# the smoke test — every lane and mode proves it can read, write and answer
# --------------------------------------------------------------------------- #
# A command that cannot read its input is wrong for every unit it is given, and found at the
# first one it fails the way a unit fails: each unit spends its allowances and publishes an
# error. So before the first unit of a run, every lane and mode the run can launch is given
# one task nothing but a working command can do, and Python judges the answer. Every lane
# and mode, not only those the units planned so far use: a fresh plan's only write-capable
# unit is the probe on one lane, and the other lane's write-capable command is first launched
# with the verifiers, after the whole reading round has been paid for.
SMOKE_DIR = "smoke"                 # under dispatch/, apart from every unit
SMOKE_NONCE_NAME = "nonce.txt"      # under the worker's input directory
SMOKE_WRITE_NAME = "smoke.txt"      # in a write-capable worker's empty working directory
# The task is one read and one line, so the bound is far below a unit's. A smoke that hangs
# holds the whole run before it has started.
SMOKE_DEADLINE = 300.0
SMOKE_SCHEMA = {"type": "object", "additionalProperties": False,
                "required": ["ok", "nonce"],
                "properties": {"ok": {"type": "boolean"}, "nonce": {"type": "string"}}}


def smoke_id(lane: str, mode: str) -> str:
    """The name a smoke attempt is recorded under, which no unit id can be."""
    return f"{SMOKE_DIR}/lane-{lane}-{mode}"


def smoke_payload(nonce_path: Path, write_path: Path | None,
                  nonce: str | None = None) -> str:
    """The smoke task. **A read-only smoke never asks for a write**: a correct read-only
    sandbox refuses one, and the smoke would then fail the commands that are right.

    ``nonce`` is the text itself, for a confined Codex: its input is this payload on stdin,
    and the file sits outside the one directory it may read."""
    steps = ([f"The line of text is `{nonce}`."] if nonce is not None
             else [f"Read the file `{nonce_path}`. It holds one line of text."])
    if write_path is not None:
        steps.append(f"Write exactly that text, and nothing else, to the file `{write_path}`.")
    steps.append('End your reply with this JSON object, with the text from step 1 in place '
                 'of TEXT, and write nothing after it:\n\n'
                 '    {"ok": true, "nonce": "TEXT"}')
    rule = ("" if write_path is not None
            else "\nDo not write or change any file.\n")
    return ("# A smoke test\n\nThis checks that this command can read its input and answer "
            "before any real work is sent to it. Do only what it says.\n\n"
            + "\n".join(f"{number}. {step}" for number, step in enumerate(steps, start=1))
            + "\n" + rule)


# --------------------------------------------------------------------------- #
# the run — everything above, wired to one owned run directory
# --------------------------------------------------------------------------- #
BUDGET_NAME = "budget.json"


def generation_budget_name(generation: int) -> str:
    return f"budget-g{generation}.json"


def generation_pin_name(generation: int) -> str:
    return f"adapter-pin-g{generation}.json"


def read_budget(path: Path) -> tuple[float, float]:
    """``(spent, extended)`` in seconds from a budget file; nothing spent where it is absent."""
    record = _read_json(path)
    if not isinstance(record, dict):
        return 0.0, 0.0
    def _number(key: str) -> float:
        value = record.get(key)
        return float(value) if isinstance(value, (int, float)) else 0.0
    return _number("seconds"), _number("extended")


def recorded_capacity(path: Path) -> tuple[int | None, dict[str, int]]:
    """The ``writers`` and each lane's ``slots`` the last driver of this run claimed with,
    from its budget file: ``None`` and an empty mapping where none is recorded. Kept there
    because `status` is usually run without the adapter, and the defaults would misstate a
    run driven with others."""
    record = _read_json(path)
    if not isinstance(record, dict):
        return None, {}
    def _count(value: object) -> int | None:
        return (value if isinstance(value, int) and not isinstance(value, bool)
                and value >= 1 else None)
    slots = record.get("slots")
    lanes = {lane: _count(value) for lane, value in slots.items()
             if lane in engine.LANES} if isinstance(slots, dict) else {}
    return _count(record.get("writers")), {lane: n for lane, n in lanes.items() if n}


class Run:
    """One owned run directory, its configuration, and the loop over its rounds."""

    def __init__(self, rundir: Path, lanes: dict[str, LaneSpec], supervisor: Path, *,
                 grace: float = GRACE_DEFAULT, poll: float = 2.0,
                 max_hours: float | None = None, out=None, given: Path | None = None,
                 probe_backoff: float = PROBE_BACKOFF_DEFAULT,
                 max_capture_bytes: int = MAX_CAPTURE_BYTES_DEFAULT,
                 keep_repro_bytes: int = KEEP_REPRO_BYTES_DEFAULT,
                 disk_floor: int = DISK_FLOOR_DEFAULT,
                 build_margin: int = BUILD_MARGIN_DEFAULT,
                 budget_name: str = BUDGET_NAME, smoke_first: bool = True,
                 tolerate_unreadable_budget: bool = False):
        self.rundir = rundir
        # Whether the smoke test runs before this process's first claim, and whether it has.
        # Once per process: a resume is a new process and smokes again, because the command
        # it was started with is the one that has not been tried.
        self.smoke_first = smoke_first
        # The lane and mode pairs whose smoke passed in THIS process. No unit is launched,
        # a probe included, until every pair is in it: a smoke the provider refused said
        # nothing about the command.
        self.smoke_passed: set[tuple[str, str]] = set()
        # The synthesis generation `resynthesize` carries, which decides what it can launch.
        self._synthesis_generation: int | None = None
        # The run's budget, or a synthesis generation's own: `resynthesize` starts a budget
        # of its own rather than inheriting what the run's stages spent.
        self.budget_path = rundir / budget_name
        # The spelling the operator typed, when it is not the canonical one. Carried only so
        # the drain request works at the path the documentation names for them.
        self.given = given
        self.lanes = lanes
        self._untrusted = any(spec.untrusted for spec in lanes.values())
        # A run whose job turned execution off launches every kind with the read-only
        # command, as untrusted mode does, but on ordinary lanes: nothing is copied, no
        # unit counts against `writers`, and verifiers run in parallel within the slots.
        self._reads_only = self._untrusted or engine.read_execution_off(rundir)
        self.supervisor = supervisor
        self.grace = grace
        self.poll = poll
        self.max_hours = max_hours
        self.out = out if out is not None else sys.stdout
        self.probe_backoff = probe_backoff
        self.max_capture_bytes = max_capture_bytes
        self.keep_repro_bytes = max(0, keep_repro_bytes)
        self.disk_floor = max(0, disk_floor)
        self.build_margin = max(0, build_margin)
        self.draining = False
        # Why, when it was this program's own decision rather than an operator's. Both are
        # resumable the same way, and only the operator's is a success: a caller that did
        # not ask for the stop learns of it from the exit code or not at all.
        self.drain_reason = ""
        # The provider whose outage drained the run, so the last line can name what to wait for.
        self.drained_account = ""
        # Why the run stopped over something that is not a unit's fault. Separate from the
        # drain: both stop claiming, and only this one exits non-zero, because a caller
        # scripting this has to tell "asked to stop" from "cannot be trusted to continue".
        self.pause_reason = ""
        self._storage_faults: list[str] = []
        self._blocked_on_disk = ""
        # Once per round: the cap is enforced the first time a round finds itself short
        # of room, not on every poll, because the sweep measures every copy.
        self._swept_for_room = False
        self._paused_said: set[str] = set()
        self._unreadable_said: set[str] = set()
        # Each supervisor this process started, with the attempt it was started for: the
        # exit of a child is a fact only its parent can read, and it is read in `reap`.
        self._children: list[tuple[subprocess.Popen, Path, str]] = []
        self._units_cache: list[dict] | None = None
        self._undispatched: tuple[list[dict], frozenset[str]] | None = None
        # **A per-pass cache, and the reason is scale.** Eligibility, the capacity count,
        # the quarantine test and the drain test each walk a unit's attempts, so an
        # uncached pass re-reads every attempt of every unit five times per poll — at four
        # hundred units that is millions of reads a minute and the loop stops keeping up
        # with the workers it is supposed to be starting. Cleared at the top of every
        # adoption pass and invalidated per unit by every write, so nothing here is ever
        # read from memory across a change.
        self._attempt_cache: dict[str, list[Attempt]] = {}
        self._landed_cache: dict[str, dict | None] = {}
        self._provider_cache: dict[str, ProviderState] | None = None
        self._silent_cache: dict[tuple[str, str, int], list[Attempt]] | None = None
        self._answered_cache: set[tuple[str, str, int]] | None = None
        self._reply_generations: dict[tuple[str, str], int] = {}
        # The lane and mode pairs this process paused as silent. In memory, like the pause:
        # a restart is what runs them again, and their generation is already closed on disk.
        self._silenced: set[tuple[str, str]] = set()
        # The snapshot is read-only from the moment the run directory commits, so its size
        # is measured once; the candidate severities come from the route record, which is
        # written once and never edited.
        self._snapshot_bytes: int | None = None
        self._candidate_severities: dict[str, int] | None = None
        self._budget_started = time.monotonic()
        # Why the budget could not be read, for `status` alone. Every caller that spends or
        # extends the budget leaves `tolerate_unreadable_budget` off and gets the refusal:
        # read as zero, an unreadable budget would hand a run its whole allowance again.
        self.budget_unreadable = ""
        try:
            self._budget_base, self._extended = self._read_budget()
        except DriverError as exc:
            if not tolerate_unreadable_budget:
                raise
            self.budget_unreadable = str(exc)
            self._budget_base, self._extended = 0.0, 0.0
        self._budget_written = time.monotonic()

    # -- small accessors ---------------------------------------------------- #
    def say_usage(self) -> None:
        """What the run's workers used, said before the line naming the report, which stays
        last. A record that cannot be read costs these lines and never the finished run."""
        lines: list[str] = []
        _readable(lines, "the tokens used", lambda: _usage_lines(self))
        for line in lines:
            self.say(line)

    def say(self, line: str) -> None:
        self.out.write(line + "\n")
        with contextlib.suppress(Exception):
            self.out.flush()

    def units(self) -> list[dict]:
        if self._units_cache is None:
            self._units_cache = _units(self.rundir)
        return self._units_cache

    def unit_row(self, unit_id: str) -> dict:
        for unit in (self._units_cache or self.units()):
            if unit.get("id") == unit_id:
                return unit
        raise DriverError(f"{self.rundir / engine.UNITS_FILE_NAME} lists no unit {unit_id!r}")

    def attempts(self, unit_id: str) -> list[Attempt]:
        cached = self._attempt_cache.get(unit_id)
        if cached is None:
            cached = read_attempts(self.rundir, unit_id, grace=self.grace)
            self._attempt_cache[unit_id] = cached
        return cached

    def terminal(self, unit_id: str) -> bool:
        if unit_id in self.undispatched():
            return True
        if unit_id not in self._landed_cache:
            self._landed_cache[unit_id] = landed(self.rundir, unit_id)
        return self._landed_cache[unit_id] is not None

    def undispatched(self) -> frozenset[str]:
        """The units the engine listed with ``dispatch`` false: an item over its lane's
        hard ceiling. Never sent to a model and counted finished, so a round ends without
        them; their evidence stays where the engine put it, and the report names what the
        stage did not do for them."""
        units = self.units()
        if self._undispatched is None or self._undispatched[0] is not units:
            self._undispatched = (units, frozenset(
                unit["id"] for unit in units if unit.get("dispatch") is False))
        return self._undispatched[1]

    def invalidate(self, unit_id: str | None = None) -> None:
        """Forget what was read. Called by every write, so the next question is answered
        from disk — the state is on disk and this cache is only ever a pass's worth."""
        # Always, whichever unit changed: the breaker is derived from EVERY unit's attempts,
        # so one unit's new disposition is what pauses a provider for all of them.
        self._provider_cache = None
        self._silent_cache = None
        self._answered_cache = None
        self._reply_generations.clear()
        if unit_id is None:
            self._attempt_cache.clear()
            self._landed_cache.clear()
            self._units_cache = None
        else:
            self._attempt_cache.pop(unit_id, None)
            self._landed_cache.pop(unit_id, None)

    def granted(self, unit_id: str) -> int:
        """Extra launches an operator granted this unit, summed from durable records.

        Each grant is its own file, so the records are appended to and never edited, and a
        replay reaches the same ceiling every time.
        """
        total = 0
        for path in grant_files(self.rundir / engine.DISPATCH_DIR / unit_id):
            record = _read_json(path)
            if isinstance(record, dict) and isinstance(record.get("launches"), int):
                total += max(0, record["launches"])
        return total

    # -- the time budget ---------------------------------------------------- #
    def _read_budget(self) -> tuple[float, float]:
        """``(spent, extended)`` from this run's budget file. Two numbers, not one: an
        extension is credit granted, and subtracting it from the spend cannot represent more
        credit than has been spent — one hour spent and two hours granted bought one hour."""
        return read_budget(self.budget_path)

    def spent(self) -> float:
        """Accumulated **driver uptime**, across restarts. Downtime is not counted: a run
        left alone overnight has not spent its budget, and each process measures its own
        share with a monotonic clock so a system clock change cannot move it."""
        return self._budget_base + (time.monotonic() - self._budget_started)

    def save_budget(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._budget_written < 60.0:
            return
        self._budget_written = time.monotonic()
        with contextlib.suppress(engine.ReviewPanelError, OSError):
            _write_json(self.budget_path,
                        {"seconds": round(self.spent(), 3),
                         "extended": round(self._extended, 3),
                         "writers": run_writers(self.lanes)[0],
                         "slots": {lane: spec.slots for lane, spec in self.lanes.items()}})

    def extend(self, hours: float) -> None:
        """Let this run use ``hours`` beyond ``--max-hours``, as an absolute figure.

        The grant is kept as its own number and persisted, so every hour asked for is an
        hour given — including on a run that has barely spent anything, where taking the
        grant off the spend would throw most of it away.

        **Set, never added.** The run's own advice on a spent budget is to run the same
        command again, and an operator who does that has `--extend` in the command line
        every time — on every restart after a crash, a pause or a drain, not only the one
        that asked for more time. So the flag sets the grant to the figure it names, and a
        restart carrying the same flag leaves the grant where it was; a figure added per
        invocation grows with every restart and sets no limit at all. Asking for more is a
        larger number.
        """
        self._extended = max(0.0, hours) * 3600.0
        self.save_budget(force=True)

    def over_budget(self) -> bool:
        return (self.max_hours is not None
                and self.spent() >= self.max_hours * 3600.0 + self._extended)

    # -- the drain request --------------------------------------------------- #
    @property
    def drain_flag(self) -> Path:
        """The canonical request path — the one `status` and startup print."""
        return drain_flags(self.rundir)[0]

    def stop_requested(self) -> bool:
        """Whether this run has been asked to stop claiming.

        Two ways in, and the file is the one that works everywhere: a `SIGTERM` handler
        where signals are delivered, and `<rundir>.drain` on every platform including the
        one where they are not. Latched once read, so the answer cannot change under a pass
        and the reason is announced once.

        **A flag the host will not describe stops the run rather than being passed over.**
        Read as "no stop was requested", it claims and launches more attempts after an
        operator asked it not to — and the operator, who has the run's only control and used
        it exactly as documented, has no way to tell that from a driver that simply has not
        looked yet. Stopping is also what they asked for.
        """
        if self.draining:
            return True
        found = None
        for path in drain_flags(self.rundir, self.given):
            if _present(path):
                found = path
                break
        if found is not None:
            self.draining = True
            self.say(f"draining: {found} is present, so no new attempts will be claimed")
            _progress(self.rundir, "drain requested by file")
        return self.draining

    # -- 3.3 eligibility ---------------------------------------------------- #
    def quarantined(self, unit_id: str) -> str | None:
        """Why this unit cannot be worked on, or ``None``.

        Derived, like everything else: an attempt whose outcome nobody can prove, or a
        launch ceiling reached. Both have exactly one exit, and it is an operator command
        that writes a durable record.
        """
        if self.terminal(unit_id) or unit_resolution(self.rundir, unit_id) is not None:
            return None
        for attempt in self.attempts(unit_id):
            if attempt.state in (UNCERTAIN, ORPHAN_CLAIM):
                return (f"{attempt.name} is {attempt.state}: its outcome cannot be proven, "
                        f"so it is never re-spawned and never landed")
        budget = self.budget(unit_id)
        # Asked in the same order `_intended` asks it: a unit that has spent its allowances
        # is not quarantined, it is a unit whose answer is the error the next adoption pass
        # publishes. Naming it quarantined would send an operator to `resolve-unit` over a
        # unit that needs nothing.
        if budget.exhausted:
            return None
        if budget.at_ceiling:
            return (f"{budget.launches} launches with no answer, which is the hard stop; "
                    f"repeated infrastructure faults are not this unit's answer")
        return None

    def eligible(self, unit_id: str) -> bool:
        if self.terminal(unit_id) or self.quarantined(unit_id) is not None:
            return False
        if unit_resolution(self.rundir, unit_id) is not None:
            # Decided against, and the publication is a pass away. Authorizing another
            # launch here would spend a launch on a unit whose answer is already written.
            return False
        attempts = self.attempts(unit_id)
        for attempt in attempts:
            # A unit with anything still in flight, or decided and not yet adjudicated, has
            # an active attempt. Spare capacity is NOT authorization: a retry is authorized
            # by the previous attempt's disposition and by nothing else.
            if attempt.state in (RUNNING, UNCERTAIN, ORPHAN_CLAIM, DECIDED, RESOLVED):
                return False
        dispositions = [a.disposition for a in attempts if a.disposition is not None]
        if dispositions and dispositions[-1].get("outcome") == ACCEPTED:
            return False
        budget = self.budget(unit_id)
        return not budget.exhausted and not budget.at_ceiling

    def reserving(self) -> dict[str, int]:
        """How many of each lane's slots are spoken for.

        ``uncertain`` and ``orphan-claim`` **keep their reservation** — the worker may
        still be alive — and so does an operator-failed attempt with no attestation. A
        reservation released on a guess is a second worker started beside a live one.
        """
        counts = {lane: 0 for lane in engine.LANES}
        for unit in self.units():
            lane = unit.get("lane", engine.LANES[0])
            for attempt in self.attempts(unit["id"]):
                if _reserves_capacity(attempt):
                    counts[lane] = counts.get(lane, 0) + 1
        # A smoke's worker uses a slot of its lane like a unit's, under the same rule.
        for attempt in self.smoke_attempts():
            if _reserves_capacity(attempt):
                lane = str((attempt.argv or {}).get("lane"))
                counts[lane] = counts.get(lane, 0) + 1
        return counts

    def writers_running(self) -> int:
        """Write-capable attempts in flight, run-wide.

        Bounded across both lanes by ``writers``, not per lane: separate directories are not
        separate ports, caches or credentials, so two reproductions at once can fail each
        other for environmental reasons and the verdict would read as the code's fault. More
        than one at once is the operator's claim that theirs do not.
        """
        total = 0
        for unit in self.units():
            if not self.writes(unit):
                continue
            for attempt in self.attempts(unit["id"]):
                # The SAME predicate the lane reservation uses. Two spellings of "may still
                # be running" let an unattested operator-failed writer hold a slot while
                # this count ignored it, so a second reproduction started beside a worker
                # that may still have had the ports, caches and credentials they share.
                if _reserves_capacity(attempt):
                    total += 1
        return total

    def supervisor_argv(self, lane: LaneSpec, spec: ModeSpec, values: dict[str, str],
                        cwd: Path, attempt_path: Path, transcript: Path, *,
                        idle: float | None = None, deadline: float | None = None
                        ) -> tuple[list[str], dict[str, str]]:
        """The supervisor's argv for one attempt of ``spec``, and the settings it carries
        in its environment. A smoke attempt is built here too, so what it proves is the
        command a unit is launched with.

        A confined Codex reads only ``cwd``, so its payload goes on stdin and its prompt
        says that it does. An untrusted Claude is given no ``--cwd``: the supervisor starts
        it in an empty directory, names ``cwd`` and the input as the directories it may
        read, and its prompt says where ``cwd`` is."""
        confined = is_confined(lane, spec)
        claude = lane.untrusted and not confined
        if confined:
            values = {**values, "prompt": CONFINED_PROMPT}
        elif claude:
            values = {**values, "prompt": values["prompt"]
                      + UNTRUSTED_CLAUDE_WHERE.format(cwd=values["cwd"])}
        rendered = _render(spec.command, values, lane)
        settings, carried = _lane_settings(lane)
        if confined:
            settings = ["--stdin-file", values["payload"], *settings]
        where = ([arg for name in UNTRUSTED_READ_VALUES
                  for arg in ("--untrusted-read", values[name])] if claude
                 else ["--cwd", str(cwd)])
        argv = [sys.executable, str(self.supervisor),
                "--idle", str(spec.idle if idle is None else idle),
                "--deadline", str(spec.deadline if deadline is None else deadline),
                *where, "--display", str(attempt_path / DISPLAY_NAME),
                "--findings", str(transcript), "--result-mode", spec.result_mode,
                # **Both opt-in flags, on every spawn, and neither is optional here.**
                # Without the detail a quota refusal reaches this program as "the reviewer
                # exited 1" and every pending unit spends its allowance against an account
                # that is already refusing. Without the cap one worker's runaway output is
                # held whole in the supervisor's memory, four hundred times over.
                "--status-detail",
                "--max-capture-bytes", str(self.max_capture_bytes),
                # On every launch, smokes included, so the check is on the argv that runs.
                *(["--untrusted"] if lane.untrusted else []),
                *settings, "--", *rendered]
        return argv, carried

    # -- 3.1 spawn ---------------------------------------------------------- #
    def spawn(self, unit: dict, probe: bool = False) -> bool:
        """Claim an attempt for ``unit`` and launch it. False when nothing was claimed.

        The caller has to be able to tell an aborted spawn from a claimed one, because a
        spawn that stops on a drain request is not work in flight and not work refused —
        it is work not started.

        ``probe`` marks this attempt as the one question asked of a paused provider. It is
        an ordinary attempt in every other respect — a probe that answers lands its unit —
        and it is recorded at spawn, because what a probe is asking about is the generation
        it was launched into.
        """
        unit_id = unit["id"]
        named = unit.get("lane")
        if named not in self.lanes:
            raise DriverError(
                f"{unit_id} is listed against lane {named!r}, which the adapter config "
                f"does not describe; the listing and the configuration disagree")
        lane = self.lanes[named]
        mode = WRITE_CAPABLE if self.writes(unit) else READ_ONLY
        spec = lane.modes[mode]
        base = self.rundir / engine.DISPATCH_DIR / unit_id
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _spawn_refused(
                base, exc, "created",
                f"cannot create the dispatch directory for {unit_id}: {exc}") from exc
        # **Everything slow happens BEFORE the claim.** A write-capable unit's working
        # directory is a copy of the whole snapshot, and preparing it after the claim puts
        # a directory copy inside the window between claiming an attempt and describing it
        # — so a kill during that copy leaves a claim nobody can describe, which quarantines
        # the unit and stops the run for an operator. It is not a narrow window: it is as
        # long as the copy. Done first, a kill here leaves an `in/` and `work/` directory
        # no attempt names, which is disk rather than a stopped run, and the claim and its
        # record become two adjacent writes, with nothing between them.
        token = reserve_token(self.rundir)
        try:
            inbox, outbox, cwd = prepare_worker_paths(self.rundir, unit, token,
                                                      self.writes(unit))
        except OSError as exc:
            # The volume's failure is resumable -- free space, run the same command again --
            # and exits as a stop, not a refusal, so the operator is told which it is.
            # Anything else is refused by name with nothing claimed, so the run stops where
            # an operator can see why rather than in a traceback with a half-made copy
            # behind it.
            raise _spawn_refused(
                self.rundir, exc, "copied",
                f"cannot prepare a working directory for {unit_id}: {exc}") from exc
        transcript = outbox / TRANSCRIPT_NAME
        # **Asked AGAIN, here, with the preparation done and the claim one line away.**
        # Moving the copy before the claim closed one window and opened another: the copy
        # can take minutes, so a signal or an expiring budget arriving inside it would be
        # answered by claiming and launching a worker that then runs for its whole deadline
        # — after this program had said nothing more would start. Nothing is claimed yet, so
        # aborting here leaves only the prepared directories, which are removed below.
        if self.stop_requested() or self.over_budget():
            # Tidying, and it decides nothing: no attempt was claimed, so a directory that
            # would not come away is a leak the reclamation sweep names on a later pass and
            # never a record anything reads.
            for path in (inbox, outbox, self.rundir / "work" / token):
                remove_tree(path, self.rundir)
            _progress(self.rundir, f"{unit_id} not claimed: the run was asked to stop "
                                   f"while its working directory was being prepared")
            return False
        # The claim: exclusive `mkdir`, which is the one thing two processes cannot both
        # do. The index walks up from the highest existing name rather than a counter,
        # because a counter is a second authority and a crash between incrementing it and
        # claiming would hand one name to two spawns.
        index = len(attempt_dirs(self.rundir, unit_id))
        attempt_path = None
        while attempt_path is None:
            candidate = base / f"a{index}"
            try:
                candidate.mkdir()
            except FileExistsError:
                index += 1
                continue
            except OSError as exc:
                raise _spawn_refused(candidate, exc, "claimed",
                                     f"cannot claim {candidate}: {exc}") from exc
            attempt_path = candidate
        values = {
            "input": str(inbox),
            "payload": str(inbox / engine.PAYLOAD_NAME),
            "schema": str(inbox / engine.SCHEMA_NAME),
            "cwd": str(cwd),
            "transcript": str(transcript),
            "prompt": (f"Read {inbox / engine.PAYLOAD_NAME} in full and do exactly what "
                       f"it says."),
            "model": lane.model,
        }
        argv, carried = self.supervisor_argv(lane, spec, values, cwd, attempt_path,
                                             transcript)
        record = {
            "argv": argv, "adapter": lane.adapter, "lane": unit.get("lane"),
            "account": lane.account, "generation": self.generation(lane.account),
            "mode": mode, "reply_generation": self.reply_generation(named, mode),
            "permission": spec.permission, "cwd": str(cwd), "kind": unit.get("kind"),
            # The PROVIDER probe of the breaker, which is a different thing from the
            # engine's capability-probe unit kind. Recorded at spawn because an incident is
            # grouped by what an attempt was launched into, never by what was known when it
            # reported.
            "probe": bool(probe),
            "spawn_time": _now(), "deadline": spec.deadline, "token": token,
            "transcript": str(transcript),
            "unit": unit_id, "attempt": attempt_path.name,
        }
        # **Atomically, and BEFORE the launch.** A claim with no complete spawn record is
        # an `orphan-claim` — an attempt nobody can describe — which quarantines its unit
        # rather than being quietly reused.
        _write_json(attempt_path / ARGV_NAME, record)
        _index(self.rundir, token, unit_id, attempt_path.name)
        _progress(self.rundir, f"{unit_id} {attempt_path.name} spawning "
                               f"(lane {unit.get('lane')}, {mode}"
                               f"{', provider probe' if probe else ''})")
        try:
            # stdout is redirected into the attempt's own `status.txt`, inherited by the
            # child. The supervisor prints its one status line last and flushes it, so the
            # outcome record lands even when this driver is gone by the time it does.
            # stderr goes to a file of its own beside it: a supervisor that exits before
            # that line has said why on stderr and nowhere else, and discarded, its death
            # read as a worker still running until its deadline and grace had passed.
            handle = open(attempt_path / STATUS_NAME, "wb")
            try:
                errors = open(attempt_path / STDERR_NAME, "wb")
            except OSError:
                handle.close()
                raise
        except OSError as exc:
            # **The same outcome as a failed spawn, because that is what this is.** The
            # attempt directory and a complete `argv.json` are already on disk when this
            # runs, and nothing has been started. So it is adjudicated here, as a failed
            # spawn is, and the disposition records that nothing launched. An attempt with
            # `argv.json` and no status reads as running until its deadline and grace pass,
            # then as `uncertain`, which quarantines its unit for an operator.
            return self._record_no_launch(unit_id, attempt_path, index, exc, probe)
        # Passed only when the lane carries a setting, so a lane with none starts its
        # supervisor exactly as it always has.
        extra = {"env": {**os.environ, **carried}} if carried else {}
        try:
            with handle, errors:
                child = subprocess.Popen(
                    argv, stdout=handle, stderr=errors,
                    stdin=subprocess.DEVNULL, cwd=str(self.rundir),
                    **extra, **_own_process_group())
        except UnicodeEncodeError as exc:
            # Never quoted when a setting is what failed: the error names a character of its
            # value. Anything else — the argv, a path — is reported as itself.
            if any(not _encodable(value) for value in carried.values()):
                return self._record_no_launch(unit_id, attempt_path, index, ValueError(
                    "a setting could not be passed in this platform's encoding"), probe)
            return self._record_no_launch(unit_id, attempt_path, index, exc, probe)
        except (OSError, ValueError) as exc:
            return self._record_no_launch(unit_id, attempt_path, index, exc, probe)
        self._children.append((child, attempt_path, unit_id))
        self.invalidate(unit_id)
        return True

    def reap_children(self) -> None:
        """Forget the supervisors that have exited, and record the ones that said nothing.

        **An exit with no status is an ended execution, and it is written down here
        because nothing else can see it.** The attempt's state is read from disk, where a
        supervisor that died before printing its status line is indistinguishable from one
        still working: it stays `running` until its deadline and grace pass, an hour at the
        defaults, and every attempt after it on that lane waits its turn behind a process
        that is not there. A supervisor that crashes before printing it -- one run under a
        Python too old for it, for instance -- does that to every attempt.

        Only the process that spawned the supervisor can know it exited, so this is the
        one place the driver writes a status record, and only over an empty one: the
        child has exited, so nothing else will write there, and a record that is already
        complete stands. A resumed driver never spawned the child and cannot tell; for it
        the deadline is still the answer, which is what the deadline is for. So is the
        deadline on Windows, and for a supervisor a signal killed anywhere, because those
        exits say nothing about whether the worker is still running.
        """
        still = []
        for child, attempt_path, unit_id in self._children:
            code = child.poll()
            if code is None:
                still.append((child, attempt_path, unit_id))
                continue
            try:
                # Read as bytes first, so a file the host refuses to hand over is told apart
                # from one holding no record. `read_status` answers None for both, and
                # writing over a file this program could not read would put a record on top
                # of one that may already be there.
                (attempt_path / STATUS_NAME).read_bytes()
            except OSError as exc:
                self.say(f"{unit_id} {attempt_path.name}: the supervisor exited {code} and "
                         f"its status file could not be read: {exc}")
                continue
            if read_status(attempt_path / STATUS_NAME) is not None:
                continue
            if os.name != "posix" or code < 0:
                # **Killed from outside, and its worker may be alive.** The supervisor starts
                # its reviewer in a session of its own, so a kill of the supervisor -- the
                # memory killer, an operator's kill -9 -- leaves that reviewer running with
                # nothing to stop it. A record here would count as proof the execution ended
                # and release the slot, and the resumed run would start a second worker
                # beside the live one, which is the exact thing the `--stopped-confirmed`
                # attestation exists to prevent. Left unrecorded, the attempt reaches
                # `uncertain` at its deadline and waits for that attestation. On POSIX a
                # death by signal is a negative code and an exit on the supervisor's own
                # path, which has stopped its reviewer or never started one, is not. Windows
                # reports a terminated process with an ordinary exit code, so there the two
                # cannot be told apart and nothing is recorded: the deadline is the answer,
                # as it is for a resumed driver.
                _progress(self.rundir, f"{unit_id} {attempt_path.name} supervisor exited "
                                       f"{code} without a status; its worker may still be "
                                       f"running, so the attempt keeps its slot until its "
                                       f"deadline")
                continue
            record = {
                "status": "error",
                "reason": f"the supervisor exited {code} without reporting a status",
                "supervisor_exit": code,
                "stderr_tail": _stderr_tail(attempt_path / STDERR_NAME),
            }
            try:
                with open(attempt_path / STATUS_NAME, "ab") as handle:
                    # On its own line: whatever partial line the supervisor left is not
                    # a record, and the reader takes the last line that is one.
                    handle.write(b"\n" + json.dumps(record).encode("utf-8") + b"\n")
            except OSError as exc:
                # Left unrecorded rather than raised: the attempt then reads as running
                # and reaches `uncertain` at its deadline, which is the cautious answer,
                # and a refused write is reported where the operator reads.
                self.say(f"{unit_id} {attempt_path.name}: the supervisor exited {code} "
                         f"without a status and the record could not be written: {exc}")
                continue
            _progress(self.rundir, f"{unit_id} {attempt_path.name} supervisor exited "
                                   f"{code} without a status")
            self.invalidate(unit_id)
        self._children = still

    def _record_no_launch(self, unit_id: str, attempt_path: Path, index: int,
                          exc: BaseException, probe: bool = False) -> bool:
        """Adjudicate an attempt that was claimed and never started. Returns ``True``,
        because a claim that was adjudicated is a spawn that happened and the caller counts
        it.

        The one outcome the supervisor cannot record, because it never ran — and there is
        more than one way to reach it: the spawn itself can fail, and so can opening the
        file the spawn was going to write its status into.

        **A launch the volume stopped is not a launch the supervisor failed.** `launch-failed`
        has a failure allowance because it means the supervisor could not start
        — not because the disk broke. Read as that, three storage faults publish
        `error.txt` as this unit's answer while the thing to fix is the volume. Classified
        before the charging disposition is built, so what is recorded charges nothing, and
        the fault is noted so the run pauses.

        **Computed whole, then committed once.** This wrote a provisional record and then
        unlinked and replaced it, which makes "immutable" a claim replay cannot rely on: a
        kill between the two leaves a unit whose last disposition says publish nothing while
        its allowances are spent — neither eligible nor terminal, and nothing any pass can
        finish — and a kill after the unlink loses an adjudication that had already been
        made.
        """
        storage = isinstance(exc, OSError) and _is_storage_exception(exc)
        failure = {
            "attempt": attempt_path.name, "unit": unit_id,
            "outcome": INFRASTRUCTURE if storage else LAUNCH_FAILED,
            "reason": f"the supervisor could not be started: {exc}",
            # Nothing was started, whichever of the two this is. The predicate every
            # cleanup and capacity question asks reads this: without it the attempt
            # holds its slot and protects a working copy for the rest of the run,
            # waiting on a worker that does not exist.
            "launched": False,
            "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        }
        if storage:
            failure["storage_fault"] = True
        if probe:
            failure["probe"] = True
        others = [(att.index, att.disposition) for att in self.attempts(unit_id)
                  if att.disposition is not None and att.index != index]
        ordered = [record for _index, record
                   in sorted([*others, (index, failure)], key=lambda pair: pair[0])]
        failure["intended_publication"] = _intended(ordered, self.granted(unit_id),
                                                    self.uncharged(unit_id))
        _write_json(attempt_path / DISPOSITION_NAME, failure)
        _progress(self.rundir, f"{unit_id} {attempt_path.name} -> {failure['outcome']}")
        if storage:
            # Noted and acted on in the same pass, so the claim after this one does not
            # go out against the same failing volume.
            self.note_storage_fault(f"{unit_id} {attempt_path.name}: "
                                    f"{failure['reason']}")
            self.reconcile_storage()
        self.invalidate(unit_id)
        return True

    def writes(self, unit: dict) -> bool:
        """Whether ``unit`` runs with its lane's write-capable command in this run."""
        return unit.get("kind") in WRITE_CAPABLE_KINDS and not self._reads_only

    # -- 3.0 the smoke test ------------------------------------------------- #
    def smoke_pairs(self) -> list[tuple[str, str]]:
        """Every lane and mode this command can launch: all of them for a run, and for
        `resynthesize` the lanes its synthesis units are on, in the modes those kinds run.
        An untrusted run launches only the read-only command, which can write nothing, so a
        write smoke there would fail the one command the run is allowed; a run whose job
        turned execution off launches nothing else either, so it smokes nothing else."""
        if self._reads_only:
            lanes = sorted(self.lanes) if self._synthesis_generation is None else sorted(
                {str(unit.get("lane")) for unit in self.round_units(engine.SYNTHESIS_KINDS)}
                & set(self.lanes)) or [engine.LANES[0]]
            return [(lane, READ_ONLY) for lane in lanes]
        if self._synthesis_generation is None:
            return [(lane, mode) for lane in sorted(self.lanes) for mode in MODES]
        lanes = sorted({str(unit.get("lane")) for unit in self.round_units(
            engine.SYNTHESIS_KINDS)} & set(self.lanes)) or [engine.LANES[0]]
        modes = {WRITE_CAPABLE if kind in WRITE_CAPABLE_KINDS else READ_ONLY
                 for kind in engine.SYNTHESIS_KINDS}
        return [(lane, mode) for lane in lanes for mode in MODES if mode in modes]

    def smoke_attempts(self) -> list[Attempt]:
        """Every smoke attempt on disk, in name order. Apart from every unit's, so none of
        them is an answer, a charge, or a lane's execution — but each was launched into
        its provider's generation, so the breaker reads them."""
        base = self.rundir / engine.DISPATCH_DIR / SMOKE_DIR
        try:
            names = sorted(os.listdir(base))
        except OSError as exc:
            if _absent(exc):
                return []
            raise _refused(base, exc, action="enumerated") from exc
        found = []
        for name in names:
            unit = f"{SMOKE_DIR}/{name}"
            found.extend(read_attempts(self.rundir, unit, grace=self.grace))
        return found

    def smoke_test(self, pairs: Sequence[tuple[str, str]],
                   probes: frozenset[str] = frozenset()) -> bool:
        """Smoke-test each of ``pairs`` not yet passed and wait for every answer. True when
        any was launched.

        A command that fails pauses the run; a provider that refuses pauses its account, as
        it would at any attempt, and the pair stays unpassed. A smoke on an account in
        ``probes`` is that account's probe. Nothing here is a unit's, so nothing is charged
        either way.

        **Each lane's slots hold the smokes too, counted with what already holds them** — a
        unit or a smoke a previous driver left running. A pair whose lane has no slot free
        is left unpassed rather than waited on, and is smoked at the claim that finds one."""
        self.reconcile_smokes()
        held = self.reserving()
        pending = [pair for pair in pairs if pair not in self.smoke_passed]
        if not pending:
            return False
        self.say(f"smoke test: {len(pending)} lane command(s), before any of their units "
                 f"is launched")
        _progress(self.rundir, "smoke test: " + ", ".join(
            f"{lane} {mode}" for lane, mode in pending))
        running: list[dict] = []
        failures: list[str] = []
        launched = False
        while pending or running:
            if not self.stop_requested():
                for lane, mode in list(pending):
                    busy = sum(1 for item in running if item["lane"] == lane)
                    if held.get(lane, 0) + busy >= self.lanes[lane].slots:
                        if not busy:
                            pending.remove((lane, mode))
                            _progress(self.rundir, f"{smoke_id(lane, mode)} deferred: every "
                                                   f"slot of lane {lane} is held")
                        continue
                    pending.remove((lane, mode))
                    item = self._launch_smoke(lane, mode, failures,
                                              self.lanes[lane].account in probes)
                    launched = True
                    if item is not None:
                        running.append(item)
            else:
                pending.clear()
            still = []
            for item in running:
                code = item["child"].poll()
                if code is None:
                    still.append(item)
                    continue
                self._finish_smoke(item, code, failures)
            running = still
            if running:
                time.sleep(min(self.poll, 0.5))
        self.invalidate()
        if failures:
            self.request_pause(
                " ".join(failures) + " No unit was launched and nothing was charged. Correct "
                "the command in the adapter file, then run the same command again")
        self.reconcile_providers()
        self.reconcile_storage()
        return launched

    def smoke_blocking(self, providers: dict[str, ProviderState]) -> list[tuple[str, str]]:
        """The pairs not yet passed whose account is working. Any of them holds back every
        unit of every lane: a lane's reading paid for before the other lane's commands are
        shown to work is what the smoke test exists to save.

        **A pair whose account is paused or stopped by its provider holds back only its own
        lane.** A provider refusing a smoke says nothing about the command, and an outage
        holds its own lane and no other at any attempt; held here, the healthy lane waits
        on a probe of an account the round may have no unit for."""
        blocking = []
        for lane, mode in self.smoke_pairs():
            if (lane, mode) in self.smoke_passed:
                continue
            state = providers.get(self.lanes[lane].account)
            if state is not None and (state.paused or state.drain):
                continue
            blocking.append((lane, mode))
        return blocking

    def smoke_clears(self, unit: dict, providers: dict[str, ProviderState]) -> bool:
        """Whether ``unit`` may launch as far as the smoke test is concerned: its own lane
        and mode have passed in this process, and no pair on a working account is still
        unpassed."""
        lane = unit.get("lane", engine.LANES[0])
        mode = WRITE_CAPABLE if self.writes(unit) else READ_ONLY
        return (lane, mode) in self.smoke_passed and not self.smoke_blocking(providers)

    def smoke_for_claim(self, providers: dict[str, ProviderState], probed: set,
                        claimed_lane: str) -> bool:
        """Smoke what a claim is waiting on: every unpassed pair whose account is working,
        and, for the claimed unit's own account where it is paused and its probe is due,
        one of its pairs as that probe — so the question "is it back?" is asked by a smoke,
        never by a unit of a pair that has not passed. True when anything was launched.

        **Only the claimed unit's account is probed.** A refused probe drains the run, and
        a claim on another lane has nothing to ask a paused account; probed for it, a round
        with no unit on that lane would stop before the healthy lane launched anything."""
        own = self.lanes[claimed_lane].account if claimed_lane in self.lanes else None
        pairs, probes = [], set()
        for lane, mode in self.smoke_pairs():
            if (lane, mode) in self.smoke_passed:
                continue
            account = self.lanes[lane].account
            state = providers.get(account)
            if state is not None and state.paused:
                if account != own or account in probed or account in probes or not probe_due(
                        state, _now(), self.probe_backoff):
                    continue
                probes.add(account)
            elif state is not None and state.drain:
                continue
            pairs.append((lane, mode))
        if not pairs:
            return False
        probed.update(probes)
        return self.smoke_test(pairs, frozenset(probes))

    def smoke_in_flight(self) -> bool:
        """Whether a smoke a previous driver left may still be running, which keeps a round
        open as a unit's attempt would."""
        return any(attempt.disposition is None and attempt.state in (RUNNING, DECIDED)
                   for attempt in self.smoke_attempts())

    def reconcile_smokes(self) -> None:
        """Judge the smokes a killed driver left with a status and no disposition, and
        release their directories. Recorded as interrupted: what they found is the
        provider's answer for the breaker and never this process's pass or pause."""
        for attempt in self.smoke_attempts():
            if attempt.disposition is not None or attempt.status is None:
                continue
            argv = attempt.argv or {}
            token = str(argv.get("token") or "")
            mode = argv.get("mode")
            if not token or mode not in MODES:
                continue
            item = {"lane": str(argv.get("lane")), "mode": mode, "path": attempt.path,
                    "nonce": argv.get("nonce"), "inbox": self.rundir / "in" / token,
                    "work": self.rundir / "work" / token if mode == WRITE_CAPABLE else None}
            self._finish_smoke(item, 0, [], interrupted=True)

    def _launch_smoke(self, lane_name: str, mode: str, failures: list[str],
                      probe: bool = False) -> dict | None:
        lane = self.lanes[lane_name]
        spec = lane.modes[mode]
        unit = smoke_id(lane_name, mode)
        base = self.rundir / engine.DISPATCH_DIR / unit
        token = reserve_token(self.rundir)
        inbox = self.rundir / "in" / token
        # **An empty working directory, never a copy of the snapshot**: the smoke asks for
        # one file, and a copy would cost the whole snapshot's bytes and time to prove it.
        work = self.rundir / "work" / token if mode == WRITE_CAPABLE else None
        nonce = secrets.token_hex(16)
        try:
            base.mkdir(parents=True, exist_ok=True)
            if work is not None:
                work.mkdir(parents=True, exist_ok=True)
            _write_text(inbox / SMOKE_NONCE_NAME, nonce + "\n")
            _write_text(inbox / engine.PAYLOAD_NAME, smoke_payload(
                inbox / SMOKE_NONCE_NAME, work / SMOKE_WRITE_NAME if work else None,
                nonce if is_confined(lane, spec) else None))
            _write_json(inbox / engine.SCHEMA_NAME, SMOKE_SCHEMA)
        except OSError as exc:
            if _is_storage_exception(exc):
                raise StorageFault(inbox, exc) from exc
            raise _spawn_refused(inbox, exc, "prepared",
                                 f"cannot prepare the smoke test for lane {lane_name}: "
                                 f"{exc}") from exc
        cwd = work if work is not None else self.rundir / SNAPSHOT_DIR
        index = len(attempt_dirs(self.rundir, unit))
        attempt_path = None
        while attempt_path is None:
            candidate = base / f"a{index}"
            try:
                candidate.mkdir()
            except FileExistsError:
                index += 1
                continue
            except OSError as exc:
                raise _spawn_refused(candidate, exc, "claimed",
                                     f"cannot claim {candidate}: {exc}") from exc
            attempt_path = candidate
        # In the attempt's own directory: a smoke answers for no unit, so there is nothing
        # its paths could tell the worker.
        transcript = attempt_path / TRANSCRIPT_NAME
        values = {
            "input": str(inbox), "payload": str(inbox / engine.PAYLOAD_NAME),
            "schema": str(inbox / engine.SCHEMA_NAME), "cwd": str(cwd),
            "transcript": str(transcript),
            "prompt": (f"Read {inbox / engine.PAYLOAD_NAME} in full and do exactly what "
                       f"it says."),
            "model": lane.model,
        }
        deadline = min(spec.deadline, SMOKE_DEADLINE)
        argv, carried = self.supervisor_argv(lane, spec, values, cwd, attempt_path,
                                             transcript, idle=min(spec.idle, deadline),
                                             deadline=deadline)
        record = {
            "argv": argv, "adapter": lane.adapter, "lane": lane_name,
            "account": lane.account, "generation": self.generation(lane.account),
            "permission": spec.permission, "cwd": str(cwd), "kind": SMOKE_DIR,
            "mode": mode, "smoke": True, "probe": bool(probe), "spawn_time": _now(),
            "deadline": deadline, "token": token, "nonce": nonce,
            "transcript": str(transcript),
            "unit": unit, "attempt": attempt_path.name,
        }
        _write_json(attempt_path / ARGV_NAME, record)
        _progress(self.rundir, f"{unit} {attempt_path.name} spawning (lane {lane_name}, "
                               f"{mode})")
        item = {"lane": lane_name, "mode": mode, "path": attempt_path, "nonce": nonce,
                "cwd": cwd, "inbox": inbox, "work": work}
        extra = {"env": {**os.environ, **carried}} if carried else {}
        try:
            with open(attempt_path / STATUS_NAME, "wb") as handle, \
                    open(attempt_path / STDERR_NAME, "wb") as errors:
                item["child"] = subprocess.Popen(
                    argv, stdout=handle, stderr=errors, stdin=subprocess.DEVNULL,
                    cwd=str(self.rundir), **extra, **_own_process_group())
        except (OSError, ValueError) as exc:
            if isinstance(exc, OSError) and _is_storage_exception(exc):
                raise StorageFault(attempt_path, exc) from exc
            if any(not _encodable(value) for value in carried.values()):
                exc = ValueError("a setting could not be passed in this platform's encoding")
            _write_json(attempt_path / DISPOSITION_NAME, {
                "attempt": attempt_path.name, "unit": unit, "smoke": True,
                "outcome": LAUNCH_FAILED, "passed": False, "launched": False,
                "reason": f"the supervisor could not be started: {exc}",
                "judged_at": _now()})
            failures.append(f"Lane {lane_name}'s {mode} smoke test could not start its "
                            f"supervisor: {exc}.")
            for path in (inbox, work):
                if path is not None:
                    remove_tree(path, self.rundir)
            return None
        return item

    def _finish_smoke(self, item: dict, code: int, failures: list[str],
                      interrupted: bool = False) -> None:
        """Judge one smoke attempt whose supervisor has exited, and release its input and
        working directories."""
        path: Path = item["path"]
        lane, mode = item["lane"], item["mode"]
        status = read_status(path / STATUS_NAME)
        if status is None and (os.name != "posix" or code < 0):
            # **Killed from outside, and its worker may still be running**, as a unit's may
            # (see `reap_children`): left with no disposition, so it keeps its lane's slot
            # and its directories until its deadline passes and `resolve-attempt` can
            # record it stopped. A disposition here would release both under a live worker.
            _progress(self.rundir, f"{smoke_id(lane, mode)} {path.name} supervisor exited "
                                   f"{code} without a status; its worker may still be "
                                   f"running")
            failures.append(
                f"Lane {lane}'s {mode} smoke test's supervisor exited {code} without a "
                f"status, and its worker may still be running, so it keeps a slot of lane "
                f"{lane} until its deadline passes or `resolve-attempt` records it stopped.")
            return
        if status is None:
            status = {"status": "error",
                      "reason": f"the supervisor exited {code} without reporting a status",
                      "supervisor_exit": code,
                      "stderr_tail": _stderr_tail(path / STDERR_NAME)}
            # **Written to disk, not only judged**, as `reap_children` writes a unit's: the
            # status is what says the execution ended, so without it a later driver reads
            # this attempt as running and its slot stays held, and `resolve-attempt`
            # refuses an attempt already judged. A refused write is left unjudged, so the
            # attempt reaches its deadline and `resolve-attempt` can record it.
            try:
                with open(path / STATUS_NAME, "ab") as handle:
                    handle.write(b"\n" + json.dumps(status).encode("utf-8") + b"\n")
            except OSError as exc:
                failures.append(
                    f"Lane {lane}'s {mode} smoke test's supervisor exited {code} without a "
                    f"status, and the record could not be written ({exc}), so it keeps a "
                    f"slot of lane {lane} until its deadline passes and `resolve-attempt` "
                    f"records it.")
                return
        attempt = replace(read_attempt(self.rundir, smoke_id(lane, mode), path,
                                       grace=self.grace), status=status)
        record: dict = {"attempt": attempt.name, "unit": attempt.unit, "smoke": True,
                        "lane": lane, "mode": mode}
        if (attempt.argv or {}).get("probe"):
            record["probe"] = True
        if interrupted:
            record["interrupted"] = True
        failure = ""
        if status.get("status") != "ok":
            _failed_status_outcome(self, attempt, status, record, act=not interrupted)
            # The volume's, the supervisor's and the provider's are said where they are
            # decided; what is left is this command failing, which is the smoke's to say.
            if record["outcome"] == WORKER_FAILED or (
                    record["outcome"] == INFRASTRUCTURE and not record.get("storage_fault")
                    and not record.get("supervisor_refusal")
                    and "supervisor_exit" not in record):
                failure = f"its worker failed: {record['reason']}"
        else:
            failure = self._smoke_reply_fails(item, record)
        record["passed"] = record["outcome"] == ACCEPTED
        record["judged_at"] = _now()
        if record["passed"] and not interrupted:
            self.smoke_passed.add((lane, mode))
        _write_json(path / DISPOSITION_NAME, record)
        _progress(self.rundir, f"{attempt.unit} {attempt.name} -> {record['outcome']}")
        if record.get("storage_fault"):
            self.note_storage_fault(f"{attempt.unit} {attempt.name}: "
                                    f"{record.get('terminal_detail') or record['reason']}")
        if failure:
            # A worker that failed said so on stderr, in the display log; one that replied
            # without doing the task said why in its reply.
            hint = (_log_hint(path, "Its display log ended") if status.get("status") != "ok"
                    else _reply_hint(path, (attempt.argv or {}).get("transcript"),
                                     "Its reply ended"))
            line = f"Lane {lane}'s {mode} command failed its smoke test: {failure}.{hint}"
            failures.append(line)
        for where in (item["inbox"], item["work"]):
            if where is not None:
                remove_tree(where, self.rundir)

    def _smoke_reply_fails(self, item: dict, record: dict) -> str:
        """Judge a smoke reply the supervisor reported ``ok``: why it fails, or ``""``."""
        transcript = item["path"] / TRANSCRIPT_NAME
        try:
            text = transcript.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            if _is_storage_exception(exc):
                record.update(outcome=INFRASTRUCTURE, storage_fault=True,
                              reason=f"the transcript could not be read: {exc}")
                return ""
            if not _absent(exc):
                raise _refused(transcript, exc) from exc
            text = ""
        found = closing_object(text)
        try:
            answer = json.loads(found) if found is not None else None
        except (ValueError, RecursionError):
            answer = None
        if not isinstance(answer, dict):
            record.update(outcome=NO_REPLY, reason="the transcript does not end with a JSON "
                                                   "object")
            return ("its reply does not end with a JSON object, so it did not do the task; "
                    "a command that cannot read the worker's input directory ends this way")
        if answer.get("ok") is not True or answer.get("nonce") != item["nonce"]:
            record.update(outcome=REFUSED, reason="the reply does not carry the string "
                                                  "the driver wrote")
            return ("its reply does not carry the string the driver wrote under its input "
                    "directory, so it did not read it")
        if item["mode"] == WRITE_CAPABLE:
            written = item["work"] / SMOKE_WRITE_NAME
            try:
                held = written.read_text(encoding="utf-8", errors="replace").strip()
            except OSError as exc:
                if not _absent(exc):
                    raise _refused(written, exc) from exc
                held = None
            if held != item["nonce"]:
                record.update(outcome=REFUSED, reason="the file in the working directory "
                                                      "does not hold the string")
                return ("it did not write the string to a file in its working directory, so "
                        "it cannot write where a write-capable unit must")
        record.update(outcome=ACCEPTED, reason="read, wrote where asked, and answered")
        return ""

    def generation(self, account: str) -> int:
        """Which generation of ``account`` a spawn belongs to.

        Derived by replay, like every other fact here: the count of incidents a successful
        probe has closed. It is recorded in every attempt's spawn record, so an attempt
        launched before anyone knew of an outage still belongs to the incident it ran into.
        """
        path = self.rundir / engine.DISPATCH_DIR / f"{GENERATIONS_PREFIX}{account}.json"
        record = _read_json(path)
        if isinstance(record, dict) and isinstance(record.get("closed"), int):
            return max(0, record["closed"])
        return 0

    def accounts(self) -> dict[str, list[str]]:
        """Each provider account, and the lanes configured against it. Two lanes on one
        account pause together, because it is the account that is refusing."""
        found: dict[str, list[str]] = {}
        for lane, spec in self.lanes.items():
            found.setdefault(spec.account, []).append(lane)
        return found

    def fault_patterns(self, attempt: Attempt) -> tuple:
        """What counts as this attempt's provider refusing, from the configuration."""
        spec = self.lanes.get((attempt.argv or {}).get("lane"))
        return spec.fault_patterns if spec is not None else ()

    def providers(self) -> dict[str, ProviderState]:
        """Every account's breaker, derived from the attempts, cached for one pass."""
        if self._provider_cache is None:
            by_account: dict[str, list[Attempt]] = {a: [] for a in self.accounts()}
            # A smoke attempt is no unit's, and the provider refusing it is still the
            # provider refusing: it pauses the account the way any attempt would.
            for attempt in [*(attempt for unit in self.units()
                              for attempt in self.attempts(unit["id"])),
                            *self.smoke_attempts()]:
                account = (attempt.argv or {}).get("account")
                if account in by_account:
                    by_account[account].append(attempt)
            self._provider_cache = {
                account: provider_state(account, self.generation(account), attempts)
                for account, attempts in by_account.items()}
        return self._provider_cache

    # -- 6.1 a silent lane --------------------------------------------------- #
    def silent(self) -> dict[tuple[str, str, int], list[Attempt]]:
        """:func:`silent_lanes` over every unit's judged attempts, cached for one pass."""
        if self._silent_cache is None:
            self._silent_cache = silent_lanes([
                (attempt, attempt.disposition.get("outcome"))
                for unit in self.units() for attempt in self.attempts(unit["id"])
                if attempt.disposition is not None])
        return self._silent_cache

    def charges_no_reply(self, attempt: Attempt) -> bool:
        """Whether a ``no-reply`` in this attempt's lane, mode and reply generation charges:
        the generation is still open and a unit has had an answer accepted in it. A closed
        one was closed by a silent pause, so it never charges."""
        lane, mode, generation = _reply_key(attempt)
        return (generation == self.reply_generation(lane, mode)
                and (lane, mode, generation) in self.answered())

    def uncharged(self, unit_id: str, pending: tuple[Attempt, dict] | None = None) -> int:
        """How many of this unit's ``no-reply`` attempts charge nothing. ``pending`` is an
        attempt and the disposition about to be written for it, counted in place of what
        is on disk, so its own intention is decided with it."""
        judged = [(a, a.disposition) for a in self.attempts(unit_id)
                  if pending is None or a.index != pending[0].index]
        if pending is not None:
            judged.append(pending)
        return sum(1 for attempt, record in judged
                   if (record or {}).get("outcome") == NO_REPLY
                   and not self.charges_no_reply(attempt))

    def answered(self) -> set[tuple[str, str, int]]:
        """Every lane, mode and reply generation a unit has had an answer accepted in."""
        if self._answered_cache is None:
            self._answered_cache = {
                _reply_key(attempt) for unit in self.units()
                for attempt in self.attempts(unit["id"])
                if (attempt.disposition or {}).get("outcome") == ACCEPTED}
        return self._answered_cache

    def budget(self, unit_id: str) -> Budget:
        """One unit's allowances, replayed from its dispositions on disk."""
        return replay([a.disposition for a in self.attempts(unit_id)
                       if a.disposition is not None],
                      self.granted(unit_id), self.uncharged(unit_id))

    def reply_generation(self, lane: str, mode: str) -> int:
        """The open reply generation of one lane and mode, cached for one pass."""
        if (lane, mode) not in self._reply_generations:
            record = _read_json(self.rundir / engine.DISPATCH_DIR
                                / f"{REPLY_GENERATIONS_PREFIX}{lane}-{mode}.json")
            self._reply_generations[(lane, mode)] = (
                max(0, record["closed"]) if isinstance(record, dict)
                and isinstance(record.get("closed"), int) else 0)
        return self._reply_generations[(lane, mode)]

    def silent_pairs(self) -> dict[tuple[str, str], list[Attempt]]:
        """The lane and mode pairs silent in their current reply generation: paused."""
        return {(lane, mode): found for (lane, mode, generation), found
                in sorted(self.silent().items())
                if lane in self.lanes and generation == self.reply_generation(lane, mode)}

    def reconcile_silence(self) -> None:
        """Pause the run over a silent lane. Its units wait uncharged for a corrected
        command, which only an operator can give and a restart picks up.

        **The generation is closed in the same step that commits the pause.** A worker
        still running would otherwise answer while the driver drains, make the paused
        no-replies charge and publish an error, and stop the restart closing it."""
        said = []
        for (lane, mode), found in self.silent_pairs().items():
            self._close_reply_generation(lane, mode, "the lane paused as silent")
            self._silenced.add((lane, mode))
            latest = max(found, key=lambda a: float((a.argv or {}).get("spawn_time") or 0.0))
            said.append(f"lane {lane}'s {mode} command ended {len(found)} attempts with no "
                        f"JSON object closing the reply, and no unit on it has had an "
                        f"answer accepted, so the command is failing, not the units."
                        f"{_reply_hint(latest.path, (latest.argv or {}).get('transcript'))}")
        if said:
            self.request_pause(" ".join(said) + " Those attempts charged nothing. Correct "
                               "the command in the adapter file, then run the same command "
                               "again")

    def reset_silent_lanes(self) -> None:
        """Open a new reply generation for each lane and mode the last run paused as
        silent. Called at startup only: a restart is the operator saying the command is
        corrected, and the old results must not pause it again before anything launches.
        Those results stay uncharged, because their own generation is still silent."""
        for (lane, mode), _found in self.silent_pairs().items():
            # Only where a kill came between the silent disposition and the pause's own
            # closure: the pause closes its generation itself.
            self._close_reply_generation(lane, mode,
                                         "this run was started again over a silent lane")
            self.say(f"lane {lane}'s {mode} command: this run was started again, so its "
                     f"units are eligible again and charged nothing for the pause")

    def _close_reply_generation(self, lane: str, mode: str, by: str) -> None:
        generation = self.reply_generation(lane, mode)
        _write_json(self.rundir / engine.DISPATCH_DIR
                    / f"{REPLY_GENERATIONS_PREFIX}{lane}-{mode}.json",
                    {"closed": generation + 1, "closed_by": by,
                     "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())})
        _progress(self.rundir, f"lane {lane} {mode} reply generation {generation} closed: {by}")
        self.invalidate()

    def request_drain(self, reason: str, *, account: str = "") -> None:
        """Stop claiming, run-wide, and say why. Running attempts finish and the run exits
        resumable; nothing rolls into the next round. ``account`` names a provider whose
        outage is the reason, which makes the exit a stop rather than a success."""
        if self.draining:
            return
        self.draining = True
        self.drain_reason = reason
        self.drained_account = account
        self.say(f"draining: {reason}")
        _progress(self.rundir, f"drain: {reason}")

    # -- 7.1-7.2 storage ----------------------------------------------------- #
    def request_pause(self, reason: str) -> None:
        """Stop the run over something that is nobody's answer — a full disk, a read-only
        volume — and exit **non-zero**, resumable, naming what failed.

        It borrows the drain's stop-claiming half and not its exit status, and the split is
        the whole point. A drain is an operator asking for a clean stop and is a success; a
        pause is this program saying the run cannot be trusted to continue, and a caller who
        cannot tell the two apart from the exit code will restart a run straight back into
        the fault.
        """
        if self.pause_reason:
            return
        self.pause_reason = reason
        self.draining = True
        self.say(f"paused: {reason}")
        _progress(self.rundir, f"pause: {reason}")

    def note_storage_fault(self, where: str) -> None:
        """Record that an attempt's failure was the volume's, for the reconciliation below.

        Kept per process rather than replayed from the dispositions, deliberately: a
        disposition marked with a storage fault stays on disk forever, and a run resumed
        after the disk was fixed would read it and pause again before doing any work. Each
        fault stops the run once — the pass that first adjudicates it — and never again.
        """
        if where not in self._storage_faults:
            self._storage_faults.append(where)

    def reconcile_storage(self) -> None:
        """Turn a storage fault into a stop. Beside the breaker's reconciliation, for the
        same reason: the facts are already written as dispositions, so a pass that runs
        twice reaches the same place."""
        if not self._storage_faults or self.pause_reason:
            return
        self.request_pause(
            f"the volume holding {self.rundir} failed a write for "
            + "; ".join(self._storage_faults)
            + ". Nothing was charged and no unit was answered by it: free space or make "
              "the volume writable, then run the same command again")

    # -- 7.4 disk headroom --------------------------------------------------- #
    def snapshot_bytes(self) -> int:
        if self._snapshot_bytes is None:
            self._snapshot_bytes = tree_bytes(self.rundir / SNAPSHOT_DIR)
        return self._snapshot_bytes

    def headroom(self) -> str:
        """Why a write-capable unit cannot be claimed right now, or ``""``.

        A copy of the snapshot plus a margin for what a build puts in it, against free space
        less a floor. **Retained and protected copies are not counted as room that could be
        freed**: this program never deletes one to make space — a protected copy is not its
        to remove and a retained one is the evidence a verdict cites — so the space they
        hold is gone as far as this question goes, which is what free space already says.

        Below the floor the units are **not claimed**, never failed: a volume with no room
        is not a unit's answer, and a unit that was never claimed charges nothing and is
        still there when there is room again.

        **Under ``writers`` above one, every writer still running is owed its room too**:
        free space shows only what its copy holds so far, so its build margin — and its
        copy, where that is not made yet — is counted before another is admitted. At one,
        this is asked only while no writer runs, and the arithmetic is the single copy's.
        """
        free = free_bytes(self.rundir)
        if free is None:
            return ""
        needed = self.snapshot_bytes() + self.build_margin
        owed, running = self.owed_to_running_writers()
        available = free - self.disk_floor - owed
        if needed <= available:
            return ""
        return (f"a working copy needs about {needed} bytes and {free} are free, of which "
                f"{self.disk_floor} are held back as a floor"
                + (f" and {owed} are owed to {running} write-capable unit(s) still running"
                   if running else ""))

    def owed_to_running_writers(self) -> tuple[int, int]:
        """``(bytes, count)``: what the write-capable attempts still running may yet take —
        a build margin each, and a copy each whose copy is not made — or nothing at
        ``writers`` 1, where no writer runs beside another."""
        if run_writers(self.lanes)[0] <= 1:
            return 0, 0
        owed = running = 0
        for unit in self.units():
            if not self.writes(unit):
                continue
            for attempt in self.attempts(unit["id"]):
                if not _reserves_capacity(attempt):
                    continue
                running += 1
                owed += self.build_margin
                token = (attempt.argv or {}).get("token")
                if not (isinstance(token, str) and token
                        and _is_directory(self.rundir / "work" / token)):
                    owed += self.snapshot_bytes()
        return owed, running

    # -- 5.4 copies ---------------------------------------------------------- #
    def candidate_severities(self) -> dict[str, int]:
        """Each candidate's proposed severity as a rank, from the route record.

        **Only a record that is there is remembered.** The route record is written once and
        never edited, which is what makes it safe to hold — but it does not exist until
        routing writes it, and the reading round runs entirely before that. A run resumed
        mid-reading with a copy on disk asks this question, gets the empty answer that is
        correct at that moment, and would then hold it for the rest of the process: every
        copy ranks as unrankable, and the retention cap drops copies by name instead of by
        severity, keeping a nit's reproduction and deleting a blocker's. Absent is not a
        fact about the candidates, so it is not cached.
        """
        if self._candidate_severities is None:
            doc = _read_json(self.rundir / engine.CANDIDATES_FILE_NAME)
            listed = doc.get("candidates") if isinstance(doc, dict) else None
            if not isinstance(listed, list):
                return {}
            table: dict[str, int] = {}
            for candidate in listed:
                if not isinstance(candidate, dict):
                    continue
                raised = candidate.get("raised_by")
                table[str(candidate.get("id"))] = _most_severe_rank(
                    [str(row.get("severity")) for row in raised
                     if isinstance(row, dict)] if isinstance(raised, list) else [])
            self._candidate_severities = table
        return self._candidate_severities

    def copy_rank(self, unit_id: str, attempt: Attempt) -> int:
        """How severe the worst thing this copy is evidence for is.

        The verifier's revision where it made one and the raiser's proposal otherwise, which
        is the same rule the report ranks a defect by. A copy the run cannot rank sorts
        below every severity — see :data:`UNRANKED`.
        """
        revised: dict[str, str] = {}
        reply = _read_json(attempt.path / REPLY_NAME)
        verdicts = reply.get("verdicts") if isinstance(reply, dict) else None
        for verdict in verdicts if isinstance(verdicts, list) else []:
            if not isinstance(verdict, dict):
                continue
            revision = verdict.get("revision")
            if isinstance(revision, dict) and revision.get("severity") in engine.SEVERITIES:
                revised[str(verdict.get("candidate"))] = str(revision["severity"])
        proposed = self.candidate_severities()
        ranks = []
        listed = self.unit_row(unit_id).get("candidates")
        for cid in listed if isinstance(listed, list) else []:
            if str(cid) in revised:
                ranks.append(engine.SEVERITIES.index(revised[str(cid)]))
            elif str(cid) in proposed:
                ranks.append(proposed[str(cid)])
        return min(ranks) if ranks else UNRANKED

    def copies(self) -> tuple[list[Copy], list[Copy]]:
        """``(protected, retained)`` — every working copy still on disk, and why it is.

        **Protected is not retention.** A copy whose attempt cannot be shown to have stopped
        is not evidence being kept; it is a directory that is not this program's to remove,
        because the supervisor detaches its worker and that worker may still be running in
        it. So it is carried to the end of the run, named in the record, and excluded from
        the cap — a cap that counted it would delete the evidence of a unit that finished in
        order to stay under a budget spent by one that did not.
        """
        protected: list[Copy] = []
        retained: list[Copy] = []
        for unit in self.units():
            unit_id = unit["id"]
            record = landed(self.rundir, unit_id) if self.terminal(unit_id) else None
            answered = (record or {}).get("attempt")
            for attempt in self.attempts(unit_id):
                token = (attempt.argv or {}).get("token")
                if not isinstance(token, str) or not token:
                    continue
                work = self.rundir / "work" / token
                # A copy the host will not describe is not a copy that is gone. Skipped, it
                # is absent from `status` — where an operator reads which reproductions the
                # run is holding and which directories a live worker is still inside — and
                # absent from the retention arithmetic that is supposed to bound it.
                if not _is_directory(work):
                    continue
                if not _execution_ended(attempt):
                    protected.append(Copy(unit=unit_id, attempt=attempt.name, token=token,
                                          path=work, bytes=tree_bytes(work),
                                          rank=self.copy_rank(unit_id, attempt),
                                          protected=True))
                elif (record is not None and attempt.name == answered
                        and keeps_evidence(attempt)):
                    retained.append(Copy(unit=unit_id, attempt=attempt.name, token=token,
                                         path=work, bytes=tree_bytes(work),
                                         rank=self.copy_rank(unit_id, attempt),
                                         protected=False))
        return protected, retained

    def sweep_copies(self) -> None:
        """Hold retention to ``--keep-repro-bytes``, dropping **highest-severity-last**.

        Most severe first, kept while the running total fits; from the first copy that does
        not fit, that one and every less severe copy after it are deleted and **named in the
        run's record**. A reader who finds a reproduction missing has one place to look and
        a reason there.
        """
        self._finish_dropping()
        protected, retained = self.copies()
        retained.sort(key=lambda copy: (copy.rank, copy.unit, copy.attempt))
        kept: list[Copy] = []
        dropped: list[Copy] = []
        total = 0
        for copy in retained:
            if dropped or (self.keep_repro_bytes
                           and total + copy.bytes > self.keep_repro_bytes):
                dropped.append(copy)
                continue
            total += copy.bytes
            kept.append(copy)
        # **The intent is recorded before the tree is removed, and the removal is confirmed
        # after.** A kill or a fault between `rmtree` and the record destroys evidence and
        # leaves no account of why it is gone — and nothing can reconstruct one, because the
        # copy that would have been enumerated is exactly what was deleted. Written first,
        # an interrupted deletion is an entry whose directory is still there, which the next
        # pass finishes: the shape a publication already uses.
        self._record_copies(protected, kept, dropped)
        for copy in dropped:
            remove_tree(copy.path, self.rundir)
            self.say(f"dropped the working copy of {copy.unit} {copy.attempt} "
                     f"({copy.severity}, {copy.bytes} bytes): retention is capped at "
                     f"{self.keep_repro_bytes} bytes")
            _progress(self.rundir, f"{copy.unit} {copy.attempt} copy dropped over the cap")
        if dropped:
            self._finish_dropping()

    def _finish_dropping(self) -> None:
        """Complete the deletions the record says were begun, idempotently.

        Every entry the cap wrote is marked done once its directory is gone; one whose
        directory is still there is a deletion an interruption left half-made, and it is
        finished here rather than decided again. Run before the cap measures anything, so a
        copy that is on its way out is not weighed as one the run is keeping.
        """
        path = self.rundir / engine.DISPATCH_DIR / COPIES_RECORD_NAME
        record = _read_json(path)
        history = record.get("dropped") if isinstance(record, dict) else None
        if not isinstance(history, list):
            return
        changed = False
        for entry in history:
            if not isinstance(entry, dict) or entry.get("removed"):
                continue
            token = entry.get("token")
            # Only a token shape, like every other sweep here: this record is read back
            # after a crash, and a name it does not recognize is not a path to delete.
            if isinstance(token, str) and _TOKEN_RE.fullmatch(token):
                work = self.rundir / "work" / token
                if _is_directory(work):
                    remove_tree(work, self.rundir)
                    self.say(f"finished dropping the working copy of {entry.get('unit')} "
                             f"{entry.get('attempt')}, which an interruption left on disk")
                    _progress(self.rundir, f"{entry.get('unit')} {entry.get('attempt')} "
                                           f"copy deletion completed after an interruption")
                # Both questions are asked with a refusal available, because the entry this
                # writes is the run's only account of a directory nothing can enumerate any
                # more: a path the host would not describe, read as gone, is recorded as
                # deleted while it is still on disk and nothing ever looks at it again.
                if _present(work):
                    # **Done means gone.** A removal the host refused leaves the entry open,
                    # so the next pass tries again; marking it complete here would leave a
                    # directory on disk that the record says is not.
                    continue
            entry["removed"] = True
            changed = True
        if changed:
            _write_json(path, {**record, "dropped": history})

    def _record_copies(self, protected: Sequence[Copy], kept: Sequence[Copy],
                       dropped: Sequence[Copy]) -> None:
        """Write ``dispatch/copies.json`` when it would say something new.

        The dropped list is **appended to**: it records deletions, and rewriting it from
        what is on disk now would erase the only account of what a cap removed. Each entry
        carries ``removed``, which is the one thing about it that is ever revised — it is
        written before the tree is deleted and turned true once it is gone, so an entry the
        next pass finds still false is a deletion to finish rather than one to re-decide.

        **One entry per copy, however many passes it takes.** A removal the host keeps
        refusing — a file still open under it, which is the ordinary Windows case — leaves
        the directory on disk, where the next pass enumerates it and decides to drop it
        again. Appended each time, one blocked deletion becomes a record that reads as many,
        and the reconciliation this record exists for stops being idempotent.
        """
        path = self.rundir / engine.DISPATCH_DIR / COPIES_RECORD_NAME
        current = _read_json(path)
        before = current if isinstance(current, dict) else {}
        history = before.get("dropped")
        history = list(history) if isinstance(history, list) else []
        pending = {(entry.get("unit"), entry.get("attempt"), entry.get("token"))
                   for entry in history
                   if isinstance(entry, dict) and not entry.get("removed")}
        for copy in dropped:
            if (copy.unit, copy.attempt, copy.token) in pending:
                continue
            history.append({**copy.named(), "removed": False,
                            "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())})
        record = {
            "cap_bytes": self.keep_repro_bytes,
            "retained": [copy.named() for copy in kept],
            "retained_bytes": sum(copy.bytes for copy in kept),
            "protected": [copy.named() for copy in protected],
            "dropped": history,
        }
        # A run with no copies at all says nothing and writes nothing: a record of three
        # empty lists is a file every reading round would create and no reader would want.
        if record == before or not (before or protected or kept or history):
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json(path, record)

    def reclaim_leaked_tokens(self) -> list[str]:
        """Remove the worker directories a kill during preparation left behind.

        A spawn creates ``in/<token>/``, ``out/<token>/`` and ``work/<token>/`` **before** it
        claims the attempt, so a kill in that window leaves directories no attempt names —
        and a write-capable one is a whole copy of the snapshot. Nothing else collects them:
        they belong to no unit, so no landing, no cleanup and no operator command reaches
        them.

        **Every launched worker's token is on disk before the launch**, in that attempt's
        ``argv.json``, so a directory named by no attempt was never handed to anybody. Only
        the token shape is swept, and only under this run's own three directories: anything
        else there is not this program's to delete.

        **An attempt record that exists and could not be read stops the whole sweep.** The
        record is what names an attempt's token, so a read the host refused leaves a live
        worker's input, output and working directory looking exactly like a leak — and this
        would delete all three out from under it. Deletion needs two facts and an
        unreadable record establishes neither; a leak that survives an outage costs disk,
        and the other mistake costs a running worker its tree.
        """
        known, unreadable = set(), []
        for unit in self.units():
            for attempt in self.attempts(unit["id"]):
                token = (attempt.argv or {}).get("token")
                if isinstance(token, str):
                    known.add(token)
                elif not _record_absent(attempt.path / ARGV_NAME):
                    unreadable.append(f"{unit['id']} {attempt.name}")
        # A smoke releases its own directories once it is judged, and is left unjudged
        # while its worker may still be running, so only an unjudged one can be using them.
        for attempt in self.smoke_attempts():
            token = (attempt.argv or {}).get("token")
            if isinstance(token, str) and attempt.disposition is None:
                known.add(token)
            elif not isinstance(token, str) and not _record_absent(attempt.path / ARGV_NAME):
                unreadable.append(f"{attempt.unit} {attempt.name}")
        if unreadable:
            for name in unreadable:
                if name in self._unreadable_said:
                    continue
                self._unreadable_said.add(name)
                self.say(f"nothing is being reclaimed while {name}'s spawn record cannot be "
                         f"read: it names the directories its worker is using, and a sweep "
                         f"that cannot read it cannot tell them from a leak")
                _progress(self.rundir, f"{name}: unreadable spawn record; no reclamation")
            return []
        removed = []
        for area in ("in", "out", "work"):
            base = self.rundir / area
            try:
                entries = sorted(base.iterdir())
            except OSError:
                # The other tolerated read, and the same reason: skipping an area this
                # program cannot list deletes nothing. It is the sweep's own directory, not
                # a record anything is decided from, and a leak that outlives a bad volume
                # costs disk where the other mistake costs a running worker its tree. The
                # per-entry questions below are tolerated on the same terms and in the same
                # direction: an entry nobody can describe is passed over, not removed.
                continue
            for entry in entries:
                if (entry.name in known or entry.is_symlink() or not entry.is_dir()
                        or not _TOKEN_RE.fullmatch(entry.name)):
                    continue
                remove_tree(entry, self.rundir)
                removed.append(f"{area}/{entry.name}")
        return removed

    def _close_generation(self, account: str, generation: int,
                          by: str = "a probe answered") -> None:
        """Record that ``account``'s current incident is over.

        Closing is what makes every failure carrying the old number a closed incident rather
        than a recurrence, and it is what puts the unexplained-failure count back to zero —
        so a historical pair cannot re-pause a provider that has since recovered.

        ``by`` says what closed it, because the two answers are not the same claim: a probe
        closing one is this program observing the provider work, and a resume closing one is
        an operator asserting it (the resume rule below).
        """
        path = self.rundir / engine.DISPATCH_DIR / f"{GENERATIONS_PREFIX}{account}.json"
        if self.generation(account) > generation:
            return  # already closed; replaying it would skip a generation nobody used
        _write_json(path, {"closed": generation + 1, "closed_by": by,
                           "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())})
        self.say(f"{account}: {by}, so incident {generation} is closed and its units are "
                 f"eligible again")
        _progress(self.rundir, f"{account} generation {generation} closed: {by}")
        self._provider_cache = None

    def reset_drained_providers(self) -> None:
        """Close, once, the incident a previous run stopped on. Called at startup only.

        **A drained provider cannot recover on its own, and without this a resume does
        nothing at all.** The dispositions that drained the run are immutable and belong to
        a generation only a successful probe advances — so every later run re-derives the
        same drain, refuses to probe (`probe_due` declines while the drain stands), finds
        nothing eligible, and exits 0 having reviewed nothing. A run that silently does
        nothing and reports success is the failure this whole section exists to prevent.

        **An operator who starts the run again is asserting the provider is fixed**, which
        is the same assertion a probe would go out to test, so the reset is theirs to make
        by restarting and needs no command of its own. It is written as the ordinary
        generation record: a durable fact, written once, that a replay reads back rather
        than re-derives — so a poll cannot re-apply it, and the run that follows either
        works or meets the outage again as a recurrence at the new generation.
        """
        for account, state in self.providers().items():
            if state.drain:
                self._close_generation(account, state.generation,
                                       by="this run was started again over a stopped one")

    def reconcile_providers(self) -> None:
        """Act on the breakers: close what a probe answered, drain what cannot continue.

        Nothing here decides an outcome — every fact was already written as a disposition —
        so a pass that runs twice reaches the same place, and a pass that never ran leaves
        the next one with everything it needs.
        """
        for account, state in self.providers().items():
            if state.close_generation:
                self._close_generation(account, state.generation)
        for account, state in self.providers().items():
            if state.drain:
                self.request_drain(f"{account}: {state.drain}", account=account)
            elif state.paused and account not in self._paused_said:
                self._paused_said.add(account)
                self.say(f"{account} is paused: {state.paused}.{_log_hint(state.evidence)} "
                         f"Its units wait, and one probe at a time will ask whether it "
                         f"works; a probe that fails charges its unit nothing")
                _progress(self.rundir, f"{account} paused: {state.paused}")
            elif not state.paused:
                self._paused_said.discard(account)

    # -- 7.3 the snapshot ---------------------------------------------------- #
    def check_snapshot(self) -> None:
        """Stop the run if the snapshot is no longer the tree the readers were measured
        against, and harden it again either way.

        **A changed snapshot is not resumable and does not pause**: pausing says come back
        when the volume is fixed, and there is nothing here a driver can fix. Every citation
        in the report points at these bytes, and a report built half from one tree and half
        from another says nothing a reader can act on. So it is refused by name, with the
        paths, for a person to decide about.

        **A check that could not be made is not a modification.** The verification raises
        rather than reporting a difference when the host refuses it a file or the inventory,
        and that exception travels to the loop's pause: a transient fault on the volume must
        not tell an operator their completed run is unusable and to plan a new one. The
        refusal below is for a snapshot this program actually read and found changed.

        Re-hardening on the way through costs a chmod per file and covers a snapshot planned
        by a driver that predates this rule, or one somebody made writable by hand.
        """
        problems = verify_snapshot(self.rundir)
        if problems:
            raise DriverError(
                f"the snapshot under {self.rundir / SNAPSHOT_DIR} is no longer what "
                f"{INVENTORY_NAME} measured, so nothing read against it can be trusted:\n"
                + "\n".join(f"  {line}" for line in problems[:20])
                + (f"\n  ... and {len(problems) - 20} more" if len(problems) > 20 else "")
                + "\nPlan a new run; this one cannot be continued")
        harden_snapshot(self.rundir / SNAPSHOT_DIR)

    # -- 4. the adoption pass ------------------------------------------------ #
    def _finish_publication(self, unit_id: str) -> None:
        """Land the answer an adjudicated attempt intended, if the unit has not landed one.

        The first attempt in launch order carrying an intention wins, so a late attempt
        cannot displace an earlier unit's answer.
        """
        if self.terminal(unit_id):
            return
        if replay_publication(self.rundir, unit_id, self.grace):
            self.invalidate(unit_id)
            return
        # **A lane's first accepted answer makes its earlier no-replies charge.** They were
        # judged uncharged, so none of them carries an error intention, and the unit may now
        # have spent its allowances with nothing to publish them.
        attempts = self.attempts(unit_id)
        dispositions = [a.disposition for a in attempts if a.disposition is not None]
        if (attempts and len(dispositions) == len(attempts)
                and _intended(dispositions, self.granted(unit_id),
                              self.uncharged(unit_id)) == "error"):
            publish(self.rundir, unit_id, attempts[-1], "error",
                    _exhaustion_reason(dispositions))
            self.invalidate(unit_id)

    def adopt(self, only: Sequence[dict] | None = None) -> None:
        """Bring the run directory up to date without spawning anything.

        In order: finish publications a crash interrupted, adjudicate what has decided,
        publish what that decided, and release the worker directories of attempts that are
        provably finished. Every step is idempotent, because every one of them is what a
        resumed run performs before it does anything else.
        """
        # First, so a supervisor that exited without a status is adjudicated in this pass
        # rather than the next: the record it gets is what step 2 reads.
        self.reap_children()
        self.invalidate()
        answered_before = set(self.answered())
        for unit in (self.units() if only is None else only):
            unit_id = unit["id"]
            # 1. Replay unfinished publications. Never re-adjudicated: the disposition
            #    already said what this unit's answer is, and re-deciding it is how a
            #    crash between deciding and publishing turns into a different answer.
            self._finish_publication(unit_id)
            # 2. Adjudicate. A resolved attempt is adjudicated the same way a decided one
            #    is; the operator's record is simply the input.
            for attempt in self.attempts(unit_id):
                if attempt.state in (DECIDED, RESOLVED):
                    adjudicate(self, attempt)
                    self.invalidate(unit_id)
            # 3. Publish what step 2 decided, under step 1's rule.
            self._finish_publication(unit_id)
            # 4. Release worker directories, on the two-fact rule.
            if self.terminal(unit_id):
                answered = (landed(self.rundir, unit_id) or {}).get("attempt")
                for attempt in self.attempts(unit_id):
                    if _execution_ended(attempt):
                        _release_worker_paths(self.rundir, attempt,
                                              landed=attempt.name == answered)
        # 3b. **An answer accepted in this pass can spend a unit it already passed over**:
        #     the lane's first answer makes its no-replies charge. Every unit with a
        #     no-reply in a lane, mode and generation that has just answered is asked again,
        #     or the run stops with "no answer landed" over a unit whose error is due.
        newly = self.answered() - answered_before
        if newly:
            for unit in self.units():
                if any(_reply_key(attempt) in newly
                       and (attempt.disposition or {}).get("outcome") == NO_REPLY
                       for attempt in self.attempts(unit["id"])):
                    self._finish_publication(unit["id"])
        # 4b. A smoke a killed driver left is judged here once its status arrives, on every
        #     pass a round polls with, so the breakers below read what it found.
        self.reconcile_smokes()
        # 5. Recompute the breakers from what step 2 just wrote, and act on them. Last,
        #    because everything they are derived from is a disposition, and a pause read
        #    before this pass adjudicated would be one round out of date.
        self.reconcile_providers()
        # 5b. A silent lane, from the same dispositions: a command failing on every unit.
        self.reconcile_silence()
        # 6. A storage fault charged nothing and answered no unit; this is the half that
        #    stops the run. Beside the breakers because it is the same kind of step —
        #    derived state turning into a decision about the run rather than about a unit.
        self.reconcile_storage()
        # 7. The run-wide reconciliations, on a full pass only. Both walk every unit and
        #    both measure directories, so running them on the scoped pass a round does
        #    every poll would spend more time measuring copies than dispatching workers.
        if only is None:
            for name in self.reclaim_leaked_tokens():
                self.say(f"removed {name}, which a kill during preparation left behind")
                _progress(self.rundir, f"reclaimed the leaked directory {name}")
            self.sweep_copies()

    # -- 4. one round -------------------------------------------------------- #
    def round_units(self, kinds: Sequence[str]) -> list[dict]:
        """The listed units of ``kinds`` a round takes. Of the synthesis kinds, only the
        generation being built: a published generation's units are its record, never
        dispatched again, and one that never landed must not hold a later round open."""
        units = [unit for unit in self.units() if unit.get("kind") in kinds]
        if not set(kinds) & set(engine.SYNTHESIS_KINDS):
            return units
        building = engine.building_generation(self.rundir, self.units())
        return [unit for unit in units if unit.get("kind") not in engine.SYNTHESIS_KINDS
                or engine.synthesis_generation(unit) == building]

    def dispatch_round(self, kinds: Sequence[str]) -> None:
        skipped = self.undispatched()
        taken = self.round_units(kinds)
        mine = [unit for unit in taken if unit["id"] not in skipped]
        held = sum(1 for unit in taken if unit["id"] in skipped)
        self.say(f"round: {len(mine)} unit(s) of kind {', '.join(kinds)}"
                 + (f"; {held} over its lane's hard ceiling, not dispatched" if held else ""))
        # Reset HERE, where the round begins, and not inside the loop below, whose every
        # pass is one poll: a round held back for room sweeps once, not at every poll
        # interval, because the sweep measures every copy on disk — the very cost that
        # keeps it off the scoped pass. `_blocked_on_disk` below is reset per poll on
        # purpose, because it is the answer of the pass that set it.
        self._swept_for_room = False
        while True:
            self.adopt(mine)
            self.save_budget()
            claimed = 0
            smoked = False
            self._blocked_on_disk = ""
            if not (self.stop_requested() or self.over_budget()):
                reserved = self.reserving()
                writers = self.writers_running()
                providers = self.providers()
                probed: set[str] = set()
                for unit in mine:
                    # **Asked before every claim, not once per pass.** Read once above, a
                    # signal arriving during the first spawn still launches the rest of the
                    # batch — the whole of a large capacity — after this program has already
                    # said that nothing more will be claimed.
                    if self.stop_requested() or self.over_budget():
                        break
                    lane = unit.get("lane", engine.LANES[0])
                    claim, probe = self.claim_decision(unit, reserved, writers,
                                                       providers, probed)
                    if claim and self.smoke_first and not self.smoke_clears(unit,
                                                                            providers):
                        # Here, at a claim, so a run with nothing left to launch spends
                        # nothing on it. What the smoke decided is on disk, so the claim is
                        # asked again of breakers that may now be paused or closed.
                        smoked = self.smoke_for_claim(providers, probed,
                                                      lane) or smoked
                        if self.stop_requested():
                            break
                        providers = self.providers()
                        if self.smoke_blocking(providers):
                            break
                        if not self.smoke_clears(unit, providers):
                            # Its own lane's account is out; another lane's unit may go.
                            continue
                        reserved = self.reserving()
                        claim, probe = self.claim_decision(unit, reserved, writers,
                                                           providers, probed)
                    if not claim:
                        continue
                    if not self.spawn(unit, probe=probe):
                        # Aborted, not claimed: the stop condition arrived inside the
                        # preparation. Nothing is in flight for this unit and the rest of
                        # the batch is not started either.
                        break
                    if probe:
                        probed.add(self.lanes[lane].account)
                    reserved[lane] = reserved.get(lane, 0) + 1
                    if self.writes(unit):
                        writers += 1
                    claimed += 1
            # **The test is "nothing is in flight and nothing was claimed", not "nothing is
            # eligible".** A unit can be eligible and permanently unable to start — its
            # lane's slot held by an `uncertain` attempt whose worker may still be
            # alive, which is a reservation nothing releases without an operator. Asking
            # about eligibility instead spins here forever on a run that should have
            # stopped and named the attempt nobody can account for.
            # A pass that ran a smoke has changed what is claimable, and a smoke a previous
            # driver left still holds its lane's slot, so neither is a round that is over.
            if claimed == 0 and not smoked and not self._in_flight(mine) \
                    and not self._waiting_to_probe(mine) and not self.smoke_in_flight():
                # **Nothing can run, and the reason may be the volume rather than the
                # work.** A round that ends here with units held back for room would
                # otherwise report them as units with no answer, which sends an operator to
                # `resolve-unit` over a disk. The pause names the volume and exits non-zero.
                if self._blocked_on_disk:
                    self.request_pause(
                        f"there is not enough room to run a write-capable unit: "
                        f"{self._blocked_on_disk}. Nothing was claimed and nothing was "
                        f"charged; free space and run the same command again")
                return
            time.sleep(self.poll)

    def claim_decision(self, unit: dict, reserved: dict[str, int], writers: int,
                       providers: dict[str, ProviderState], probed: set,
                       now: float | None = None) -> tuple[bool, bool]:
        """Whether to claim an attempt for ``unit`` now, and whether it is the probe.

        One method rather than a run of conditions inside the loop, because what it answers
        — claim or not, and which rule said so — has to be askable without driving a whole
        round. A round takes a poll interval per pass and spawns real workers; the rules
        below are decided per unit and are what a test needs to be able to see.

        **A paused provider's units are simply not eligible**, and exactly one of them goes
        out as the probe that asks whether it works again. They have charged nothing, so
        waiting costs nothing; what is never done is moving them to the other runtime, since
        a mixed run is one the report cannot describe truthfully.
        """
        lane = unit.get("lane", engine.LANES[0])
        if reserved.get(lane, 0) >= self.lanes[lane].slots:
            return False, False
        if self.writes(unit) and writers >= run_writers(self.lanes)[0]:
            return False, False
        mode = WRITE_CAPABLE if self.writes(unit) else READ_ONLY
        if (lane, mode) in self._silenced or (lane, mode) in self.silent_pairs():
            return False, False
        if not self.eligible(unit["id"]):
            return False, False
        if self.writes(unit):
            # **Asked after eligibility, not before.** A unit that has already landed needs
            # no copy, and a disk question asked about it would record the run as held back
            # for room it never needed — which stops a round where nothing was waiting.
            # Asked before the claim and never after: a unit refused for room charges
            # nothing and is claimable again the moment there is room. Failing it here
            # would make the volume the unit's answer, which sections 7.1-7.4 exist to
            # prevent.
            short = self.headroom()
            if short:
                # Before holding the round back, enforce the retention cap once. A copy over
                # `--keep-repro-bytes` is already declared surplus — `sweep_copies` exists to
                # delete it — so the space it holds is reclaimable, and counting it as gone
                # stops a round for room that was never really taken. This is NOT the rule in
                # `headroom` bending: that rule is about a copy the run still owes somebody,
                # a protected one or the evidence a verdict cites, and neither is touched
                # here.
                #
                # Once per round, not per poll. The sweep measures every copy, which is why
                # the full pass carries it and a round's scoped pass does not; doing it again
                # on each poll would spend the round measuring instead of dispatching.
                if not self._swept_for_room:
                    self._swept_for_room = True
                    self.sweep_copies()
                    short = self.headroom()
            if short:
                self._blocked_on_disk = short
                return False, False
        spec = self.lanes.get(lane)
        state = providers.get(spec.account) if spec is not None else None
        if state is not None and state.paused:
            if spec.account in probed or not probe_due(
                    state, _now() if now is None else now, self.probe_backoff):
                return False, False
            return True, True
        return True, False

    def _in_flight(self, units: Sequence[dict]) -> bool:
        for unit in units:
            for attempt in self.attempts(unit["id"]):
                if attempt.state in (RUNNING, DECIDED):
                    return True
        return False

    def _waiting_to_probe(self, units: Sequence[dict]) -> bool:
        """Whether a paused provider has a probe coming that its back-off has not reached.

        Without this the round ends the moment a provider pauses — nothing is claimable and
        nothing is in flight — and reports every one of its units as stuck, when what is
        actually true is that the run is waiting to ask one question. A provider that can
        never be probed again (three uninformative answers, or one nobody can account for)
        is NOT waiting, and the round ends as it should.
        """
        if self.stop_requested() or self.over_budget():
            return False
        now = _now()
        for account, state in self.providers().items():
            if not state.paused or state.drain or state.probe_in_flight:
                continue
            if state.probe_unaccountable or \
                    state.uninformative_probes >= UNINFORMATIVE_PROBES_ALLOWED:
                continue
            if now >= state.last_probe_at + self.probe_backoff:
                continue  # due now, so the pass above found nothing eligible to send
            lanes = set(self.accounts().get(account, ()))
            if any(unit.get("lane") in lanes and self.eligible(unit["id"])
                   for unit in units):
                return True
        return False

    def unfinished(self, kinds: Sequence[str]) -> list[tuple[str, str]]:
        """Units of this round that have no terminal publication, with why."""
        out = []
        for unit in self.round_units(kinds):
            if self.terminal(unit["id"]):
                continue
            out.append((unit["id"], self.quarantined(unit["id"]) or "no answer landed"))
        return out

    def refuse_a_stranded_lane(self, kinds: Sequence[str]) -> None:
        """Refuse at this boundary if a lane has landed nothing and has no unit left that
        could change that.

        The same refusal the record makes at the end, made as soon as it is true. A lane is
        stranded when it has answered no unit **and** every unit addressed to it is already
        terminal: no later round re-addresses a unit that has published, so what it has
        landed at this boundary is what it will have landed at the report. Clustering and
        synthesis are model time, and spending both on a run that cannot be published buys
        the operator nothing but the wait.

        **Pending is what keeps the recovery case, and it is the whole of this rule.** A
        lane whose readers all failed has landed nothing at the end of the reading round and
        is NOT refused here: routing addresses every candidate the other lane raised to the
        lane that did not raise it, so its verification units are where it answers, and it
        is stranded only once those are terminal too. Asked on "landed nothing" alone this
        would end the run one round before the round that rescues it.

        **And the units to ask about are the ones that will exist, which is why a round with
        nothing left to finish is not asked at all.** A stage transition is what creates the
        next round's units, and a round whose own units are all terminal is a round whose
        transition has not run yet: the verification unit that answers for a silent lane is
        the thing `route` is about to write. Only a RESUMED run is ever at a boundary in that
        state — an uninterrupted one runs the stage and moves on within the same pass — so a
        question asked there is answered from a listing that is one stage out of date, and it
        strands a run a single engine call from its recovery. Let the transition happen and
        ask at the next boundary, where those units are on disk. Skipping costs nothing it
        was meant to save: a round with nothing left to finish has nothing to spawn either,
        and what this exists to prevent is a spawn.

        The check runs at every boundary rather than at a chosen one, because which round
        leaves a lane with nothing pending depends on what the run found: a run that raised
        no candidate at all addresses no verifier anywhere. Where that leaves nothing to ask
        at any boundary, the record at the end is the backstop and it refuses the same way.
        """
        if not self.unfinished(kinds):
            return
        executed = executed_provenance(self)
        pending = {lane: 0 for lane in self.lanes}
        for unit in self.units():
            lane = unit.get("lane")
            if lane in pending and not self.terminal(unit["id"]):
                pending[lane] += 1
        stranded = [lane for lane in sorted(self.lanes)
                    if not executed[lane].landed and not pending[lane]]
        if stranded:
            raise DriverError(no_landing_refusal(
                stranded, lane_descriptions(self.lanes, executed)))

    # -- 4. the loop --------------------------------------------------------- #
    def loop(self, generation: int | None = None) -> int:
        """Carry the run to its report — or, given ``generation``, carry that synthesis
        generation to its publication — or stop and say why.

        **A fault of the host ends the run here rather than where it happened.** Every
        driver read and write sits in the middle of a sequence — adjudicate, publish, record
        — and the one safe thing to do with the rest of that sequence is not to run it, so
        the operation raises and this catches it. Nothing has been inferred from a write
        that did not happen or a record nobody could read, and the exit is non-zero and
        resumable.
        """
        try:
            # Before the first round and nowhere else: a provider a previous run stopped on
            # is given one generation to prove it works, on the operator's say-so that they
            # restarted it. Inside the loop this would undo a recurrence as fast as the
            # breaker could find one.
            self.reset_drained_providers()
            self.reset_silent_lanes()
            self._synthesis_generation = generation
            return (self._run_rounds() if generation is None
                    else self._resynthesis_rounds(generation))
        except RunPaused as exc:
            self.request_pause(f"{exc}; nothing was adjudicated from it")
            self.say("the run is resumable: put right what the host refused — free space, "
                     "make the volume writable, restore the permission — and run the same "
                     "command again")
            self.say(incomplete_line(None, "once what the host refused is put right"))
            # The budget write goes to the same volume, so it is allowed to fail here. A
            # spend of a few minutes is not worth turning a named pause into a traceback.
            with contextlib.suppress(RunPaused, engine.ReviewPanelError, OSError):
                self.save_budget(force=True)
            return EXIT_STOPPED

    def _run_rounds(self) -> int:
        while True:
            marker = _marker(self.rundir)
            if marker == REPORTED_STAGE:
                self.say_usage()
                self.say(f"reported: {self.rundir / engine.REPORT_NAME}")
                self.save_budget(force=True)
                return EXIT_OK
            if marker not in ROUNDS:
                raise DriverError(
                    f"{self.rundir / engine.UNITS_FILE_NAME} is at stage {marker!r}, "
                    f"which this driver does not know how to continue from")
            # **At startup and at every round boundary**, which is what this line is: the
            # first turn of this loop is a run starting, and every later one is a round
            # about to begin. A snapshot that changed under the readers stops the run —
            # every citation in the report is against these bytes, and a reader measured
            # against other ones cannot be told apart from a reader that was wrong.
            self.check_snapshot()
            kinds, stage = ROUNDS[marker]
            # One pass over the WHOLE run before the round's own passes, which are scoped
            # to the round's units. A previous round's unit cannot be unfinished — the
            # marker does not advance until every one of them is terminal — but a resumed
            # run has read nothing yet, and this is where it reads it.
            self.adopt()
            # Between adopting and spawning, which is the last moment before this round
            # costs anything.
            self.refuse_a_stranded_lane(kinds)
            self.dispatch_round(kinds)
            # **And again now the round's workers have run, before anything consumes what
            # they produced.** The check above is the boundary this round STARTED at; a
            # worker that altered the tree during the round is caught by nobody until the
            # next boundary, and the last round has no next boundary — the marker reaches
            # `reported` and the loop returns. So the round that matters most, the one whose
            # answers are published, is the one this would otherwise never check. On Windows
            # a read-only attribute does not stop a file being created, which is exactly why
            # the snapshot check verifies the file set and not only the digests.
            self.check_snapshot()
            stopped = self._stopped(kinds)
            if stopped is not None:
                return stopped
            if marker == engine.SYNTHESIZED_STAGE and engine.synthesis_needs_round(self.rundir):
                stage = "synthesize"
            before = self.listed_ids()
            listed = _synthesis_units(self.rundir)
            if stage == "report":
                # `dispatch.json` is committed first, because `report` loads it before it
                # renders anything.
                _write_json(self.rundir / engine.DISPATCH_FILE_NAME,
                            dispatch_record(self.lanes, executed_provenance(self)))
            stopped = self._run_stage(stage)
            if stopped is not None:
                return stopped
            if stage != "report":
                self.planned(stage, before)
            # Re-read rather than assume: the marker is the commit record, and a stage that
            # returned 0 without moving it would otherwise loop here forever.
            moved = _marker(self.rundir)
            # A later synthesis round moves no marker: its commit is the units it lists.
            if moved == marker and stage == "synthesize" and marker == engine.SYNTHESIZED_STAGE \
                    and _synthesis_units(self.rundir) > listed:
                continue
            if moved == marker:
                raise DriverError(
                    f"{stage} returned success without advancing the marker, which is "
                    f"still {marker!r}; the run directory is not in a state this driver "
                    f"can continue from")

    def _stopped(self, kinds: Sequence[str]) -> int | None:
        """The exit for a round that ended without finishing — asked to stop, out of budget,
        or holding a unit no answer landed for — or ``None`` where every unit of it is
        terminal."""
        # **A stop is reported before a quarantine is**, and the order is the point: a
        # run that stopped claiming because it was asked to, or because its budget ran
        # out, leaves units with no answer for that reason and not for a defect. Naming
        # them as quarantined would send an operator to `resolve-attempt` over a run
        # that needs nothing but to be started again.
        if self.stop_requested() or self.over_budget():
            # The pause printed its reason in full when it happened; repeating it here
            # prints a long quote of the worker's reply twice.
            self.say(("paused, for the reason above; the run is resumable"
                      if self.pause_reason else
                      (f"drained: {self.drain_reason}; the run is resumable"
                       if self.drain_reason else
                       "drained on request; the run is resumable")) if self.draining
                     else f"the time budget of {self.max_hours} h is spent; run again "
                          f"with --extend <hours beyond the limit>, larger than "
                          f"{self._extended / 3600.0:g}")
            unfinished = self.unfinished(kinds)
            for unit_id, why in unfinished:
                self.say(f"  not finished: {unit_id} — {why}")
            # Last, because the last line is the one a caller reads, and above it may be a
            # hundred unit ids. Without it a drained run ends on that list and reads as done.
            self.say(incomplete_line(len(unfinished), self._resume_hint(),
                                     generation=self._synthesis_generation))
            self.save_budget(force=True)
            # Never rolls into the next round: a signal asking a run to stop must not
            # be answered by starting the next one's work. **Only a drain the operator
            # asked for is a success**; a pause and a provider outage stop the run too.
            return (EXIT_OK if self.draining and not self.pause_reason
                    and not self.drained_account else EXIT_STOPPED)
        stuck = self.unfinished(kinds)
        if stuck:
            for unit_id, why in stuck:
                self.say(f"stopped: {unit_id} — {why}")
            self.say("the run is resumable: resolve these, then run the same command "
                     "again")
            self.say(incomplete_line(len(stuck), "once these are resolved"))
            self.save_budget(force=True)
            return EXIT_STOPPED
        return None

    def _resume_hint(self) -> str:
        """What to do before running the same command again, for the stop in hand."""
        if not self.draining:
            return "with --extend, as the line above says"
        if self.pause_reason:
            return "once what the pause names is put right"
        if self.drained_account:
            return (f"once {self.drained_account} works again; the run asks it first and "
                    f"stops here again if it does not")
        return "when you are ready"

    def listed_ids(self) -> frozenset[str]:
        """The ids the listing on disk holds now, read past the cache: what a stage about
        to run will add to."""
        return frozenset(unit["id"] for unit in _units(self.rundir)
                         if isinstance(unit.get("id"), str))

    def planned(self, stage: str, before: frozenset[str]) -> None:
        """Say what ``stage`` planned, beside the listing that held ``before``. Every
        round after reading is sized from what the round before it found, so this is the
        first moment its size can be told."""
        line = planned_line(stage, before, _units(self.rundir))
        self.say(line)
        _progress(self.rundir, line)

    def _run_stage(self, stage: str) -> int | None:
        """Run one engine stage on this run: ``None`` where it succeeded, the exit for a
        pause where it met the volume, and a refusal raised where it refused the run."""
        # Under this driver's lock, so a claim on disk is one nobody holds.
        for name in clear_engine_claims(self.rundir):
            self.say(f"cleared {name}, which a killed {name.split('.')[0]} left behind")
            _progress(self.rundir, f"cleared the stranded claim {name}")
        code, out, err = _engine_stage(stage, str(self.rundir))
        if out.strip():
            self.say(out.rstrip())
        if code != 0:
            # **A stage that met the volume is the volume's failure, not the run's.**
            # The marker is the engine's own last write and a unit's answer is its own
            # read, so a failing device reaches this program as a stage refusal rather
            # than as a `RunPaused` of its own — and read as an ordinary refusal it
            # would end the run non-resumably over something a gigabyte of free space or
            # a remount fixes. The engine's message carries the path, so the pause names
            # it by quoting it.
            if _names_storage_fault(err or out):
                self.request_pause(
                    f"{stage} could not read or write: {(err or out).strip()}")
                self.say("the run is resumable: free space, or make the volume "
                         "writable, and run the same command again")
                self.say(incomplete_line(None, "once the volume has space and is writable"))
                with contextlib.suppress(RunPaused, engine.ReviewPanelError, OSError):
                    self.save_budget(force=True)
                return EXIT_STOPPED
            raise DriverError(f"{stage} refused this run:\n{err or out}")
        return None

    def _resynthesis_rounds(self, generation: int) -> int:
        """Carry synthesis generation ``generation`` of a reported run to its publication:
        each round dispatched, the next planned while the engine says one is needed, then
        its dispatch record written and the report publishing it. A publication a kill left
        part-way is finished before anything else, because until it is no reader can say
        which generation the report's files are from."""
        kinds = engine.SYNTHESIS_KINDS
        while True:
            self.invalidate()
            marker = _marker(self.rundir)
            if marker != REPORTED_STAGE:
                raise DriverError(
                    f"{self.rundir / engine.UNITS_FILE_NAME} is at stage {marker!r}, not "
                    f"{REPORTED_STAGE!r}; synthesis generation {generation} is carried only "
                    f"on a reported run")
            if engine.publication_finished(self.rundir, generation):
                self.say_usage()
                self.say(f"published synthesis generation {generation}: "
                         f"{self.rundir / engine.REPORT_NAME}")
                self.save_budget(force=True)
                return EXIT_OK
            self.check_snapshot()
            publishing = engine.publishing_generation(self.rundir) is not None
            if not publishing:
                self.adopt()
                self.dispatch_round(kinds)
                self.check_snapshot()
                stopped = self._stopped(kinds)
                if stopped is not None:
                    return stopped
            stage = ("synthesize" if not publishing and engine.synthesis_needs_round(self.rundir)
                     else "report")
            listed = _synthesis_units(self.rundir)
            before = self.listed_ids()
            if stage == "report" and not publishing:
                # Before `report`, which refuses to publish a later generation without it.
                members = [unit for unit in self.units() if unit.get("kind") in kinds
                           and engine.synthesis_generation(unit) == generation]
                _write_json(engine.generation_dispatch_path(self.rundir, generation),
                            generation_dispatch_record(generation, self.lanes, members,
                                                       executed_provenance(self, members)))
            stopped = self._run_stage(stage)
            if stopped is not None:
                return stopped
            # A later round's commit is the units it lists, and a publication's is the
            # stamp naming its generation; a stage that returned 0 with neither would
            # otherwise be called again forever.
            if stage == "synthesize" and _synthesis_units(self.rundir) > listed:
                self.planned(stage, before)
                continue
            if stage == "report" and engine.publication_finished(self.rundir, generation):
                continue
            raise DriverError(
                f"{stage} returned success without committing anything for synthesis "
                f"generation {generation}; the run directory is not in a state this driver "
                f"can continue from")


# --------------------------------------------------------------------------- #
# 8. operator reconciliation — both commands require the lock
# --------------------------------------------------------------------------- #
def resolve_attempt(rundir: Path, unit: str, attempt_name: str, *, action: str,
                    reason: str, stopped_confirmed: bool,
                    grace: float = GRACE_DEFAULT) -> str:
    """The only way out of ``uncertain`` and ``orphan-claim``.

    ``--retry`` requires the attestation that the old supervisor and its worker are gone,
    because this program cannot establish it: the supervisor detaches its worker
    deliberately. Without the attestation the command refuses rather than starting a second
    worker beside a live one.

    ``--fail`` requires it too. Without the attestation the attempt's capacity reservation
    would be kept, because execution may continue -- and only a completion the worker may
    never write would release it, which at one slot per lane can stop the lane for the rest
    of the run.
    """
    if action == "retry" and not stopped_confirmed:
        raise DriverError(
            "--retry needs --stopped-confirmed: the supervisor detaches its worker, so "
            "nothing here can establish that the old one has stopped. Confirm it yourself "
            "or use --fail")
    if action == "fail" and not stopped_confirmed:
        # The same rule as `--retry`, and for the same reason taken one step further. A
        # `--fail` without the attestation would keep the capacity reservation on purpose,
        # because execution may continue -- and only a completion the worker may never write
        # would release it. At one slot per lane, that can be the lane stopped for the rest of
        # the run: every later unit on it refused on every resume, and the only way out
        # failing each of them by hand and discarding its work. For a write-capable unit it
        # is the run's one writer lane and so every write-capable unit. Either way the
        # operator has the same two answers -- confirm the worker has stopped, or wait out
        # its deadline -- and asking for one of them here is what keeps the run from needing
        # a third.
        raise DriverError(
            f"--fail on {unit} needs --stopped-confirmed: without it the attempt's capacity "
            "reservation is never released, and at one slot per lane that stops the lane "
            "for the rest of the run. Confirm the worker has stopped, or wait out its "
            "deadline; the run then continues past it")
    if not reason.strip():
        raise DriverError("--reason is required: a resolution is a durable record of a "
                          "judgment, and one with no reason records nothing")
    path = rundir / engine.DISPATCH_DIR / unit / attempt_name
    if not _is_directory(path):
        raise DriverError(f"{path} is not an attempt of {unit}")
    # Both records are written once and never edited, so both guards are asked with a
    # refusal available. Read as "no record is there", a refusal writes a second judgment
    # over the first — and with `--retry`, starts a worker beside the one the disposition
    # this could not read had already accounted for.
    if _present(path / DISPOSITION_NAME):
        raise DriverError(
            f"{unit} {attempt_name} is already adjudicated; a disposition is written once "
            f"and never edited")
    if _present(path / RESOLUTION_NAME):
        raise DriverError(f"{unit} {attempt_name} already carries a resolution")
    # **Only an attempt nobody can account for.** A resolution supersedes any status that
    # arrives later, so one written over an attempt that is still inside its own deadline
    # throws away the outcome that attempt is about to report — and, with `--retry`, starts
    # a second worker beside a live one. `--grace` is how an operator who knows better says
    # so, because it is the same number the run reads the state with.
    state = read_attempt(rundir, unit, path, grace=grace).state
    if state not in (UNCERTAIN, ORPHAN_CLAIM):
        raise DriverError(
            f"{unit} {attempt_name} is {state}, and resolution is for an attempt whose "
            f"outcome cannot be proven. Wait for its deadline and grace to pass, or pass a "
            f"shorter --grace if you know it has stopped")
    _write_json(path / RESOLUTION_NAME, {
        "action": action, "reason": reason.strip(),
        "stopped_confirmed": bool(stopped_confirmed),
        "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    })
    _progress(rundir, f"{unit} {attempt_name} resolved by operator: {action}")
    return f"{unit} {attempt_name}: recorded an operator {action}"


def resolve_unit(rundir: Path, unit: str, *, grant: int | None,
                 fail: bool, reason: str, stopped_confirmed: bool = False,
                 grace: float = GRACE_DEFAULT) -> str:
    """The way out of the launch-limit quarantine.

    ``--grant-launches`` raises this unit's hard ceiling by a stated amount and is itself a
    durable record, so a replay reaches the same ceiling every time. ``--fail`` publishes
    the terminal error **without rewriting any historical disposition**: the record of what
    happened is never edited, only added to.

    ``--fail`` on a unit with an attempt nobody can account for needs the same attestation
    ``resolve-attempt`` needs, and for the same reason one level up: the unit's error is
    published either way, but an ``uncertain`` or ``orphan-claim`` attempt keeps its
    capacity reservation until something says its worker is gone, and a failed unit whose
    attempt still held its slot held it for the rest of the run. With the attestation those
    attempts are failed too, each with its own record, so the reservation ends.
    """
    base = rundir / engine.DISPATCH_DIR / unit
    if not _is_directory(base):
        raise DriverError(f"{base} is not a unit of this run")
    if not reason.strip():
        raise DriverError("--reason is required")
    if fail:
        # **Reconcile the pending publication BEFORE committing anything.** A unit whose
        # accepted result was published while its landing record was not looks unlanded, and
        # a decision committed on that reading is a durable intention nothing can carry out:
        # the result file is already there, publishing an error over it is refused, and
        # every later adoption picks the decision up and meets the same refusal — one unit
        # in that state stops the whole run and no command undoes it. So the order here is
        # the order this command keeps on its other path, and the order every terminal
        # outcome keeps: decide, then publish. **A command that refuses leaves nothing
        # behind.**
        if replay_publication(rundir, unit) or landed(rundir, unit) is not None:
            raise DriverError(f"{unit} has already landed its answer")
        target = unit_dir(rundir, unit)
        for name in (engine.RESULT_NAME, engine.ERROR_NAME):
            # Asked with a refusal available: read as "nothing is on disk", a terminal file
            # the host would not describe is one this command then publishes an error over,
            # and a unit carrying both a result and an error has no reading at all.
            if _present(target / name):
                # Reconciliation could not attribute it, so this rejects rather than
                # deciding over it: an answer nothing in the run accounts for is not the
                # operator's to overwrite from here.
                raise DriverError(
                    f"{target / name} is on disk and no disposition accounts for it, so "
                    f"this unit cannot be failed from here; move that file aside and run "
                    f"again, or leave it and let the run adopt it"
                )
        if unit_resolution(rundir, unit) is not None:
            raise DriverError(f"{unit} already carries an operator decision")
        # **An attempt nobody can account for outlives the unit's failure unless the
        # operator attests its worker is gone.** The capacity predicate reads the attempt,
        # never the unit: a unit-level decision says nothing about whether a detached worker
        # is still running, so releasing the slot on it would start a second worker beside
        # a live one. Asked here, before anything is written, with the same refusal
        # `resolve-attempt --fail` gives, because the operator has the same two answers.
        unproven = [attempt for attempt in read_attempts(rundir, unit, grace=grace)
                    if attempt.state in (UNCERTAIN, ORPHAN_CLAIM)]
        if unproven and not stopped_confirmed:
            names = ", ".join(attempt.name for attempt in unproven)
            raise DriverError(
                f"--fail on {unit} needs --stopped-confirmed: {names} cannot be accounted "
                f"for, and without the attestation its capacity reservation is never "
                f"released, which at one slot per lane stops the lane for the rest of "
                f"the run. Its deadline has already passed, so waiting releases nothing; "
                f"confirm the worker has stopped and pass --stopped-confirmed")
        # **The attempts' records before the unit's.** Each record on its own moves the unit
        # to the same end: an attested operator failure on an attempt is adjudicated on the
        # next adoption pass and publishes the unit's error, and the unit record below is
        # replayed the same way. Written in this order, a kill anywhere between leaves no
        # attempt still reserving its slot for a unit whose failure is already decided.
        for attempt in unproven:
            _write_json(attempt.path / RESOLUTION_NAME, {
                "action": "fail", "reason": reason.strip(), "stopped_confirmed": True,
                "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            })
            _progress(rundir, f"{unit} {attempt.name} resolved by operator: fail, with "
                              f"the unit")
        # **The record first, the publication second.** Publishing straight from here left
        # an `error.txt` no adoption pass could attribute to anything: a kill before
        # `landed.json` and the unit is not terminal, while at the launch ceiling it stays
        # quarantined forever and below it further work can still be authorized against the
        # operator's decision. Written once, the record is what makes the publication
        # replayable, so this call finishes it and a resumed run finishes it just the same.
        _write_json(base / UNIT_RESOLUTION_NAME, {
            "action": "fail", "reason": reason.strip(),
            "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        })
        _progress(rundir, f"{unit} failed by operator: {reason.strip()[:60]}")
        publish(rundir, unit, None, "error",
                f"The operator failed this unit: {reason.strip()}\n")
        return f"{unit}: published the terminal error"
    if grant is None or grant <= 0:
        raise DriverError("--grant-launches needs a positive number of launches")
    # Named from the records that are there, and a listing that under-counts writes this
    # grant over one already on disk — which is an operator's raised ceiling silently gone.
    index = len(grant_files(base))
    _write_json(base / f"{GRANT_PREFIX}{index}{GRANT_SUFFIX}", {
        "launches": int(grant), "reason": reason.strip(),
        "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    })
    _progress(rundir, f"{unit} granted {grant} more launch(es)")
    return f"{unit}: granted {grant} more launch(es)"


UNDISPATCHED_STATUS = "not dispatched, over its lane's hard ceiling"


def _never_dispatched(unit: dict) -> bool:
    return unit.get("dispatch") is False


def kind_counts(units: Sequence[dict]) -> list[tuple[str, int, int]]:
    """``(kind, units, never dispatched)`` for each kind ``units`` holds, in listing order.
    A unit over its lane's hard ceiling is counted apart, because it is listed and never
    run: counted with the rest, it would be work the run says it has and will not do."""
    counts: dict[str, list[int]] = {}
    for unit in units:
        count = counts.setdefault(str(unit.get("kind", "?")), [0, 0])
        count[0] += 1
        count[1] += _never_dispatched(unit)
    return [(kind, total, held) for kind, (total, held) in counts.items()]


def planned_line(stage: str, before: frozenset[str], units: Sequence[dict]) -> str:
    """What ``stage`` added to the listing, which held the ids ``before``: how many units,
    of which kinds, and how many of them will never be dispatched."""
    new = [unit for unit in units if unit.get("id") not in before]
    held = sum(1 for unit in new if _never_dispatched(unit))
    return (f"{stage} planned {len(new)} unit(s)"
            + (": " + ", ".join(f"{total} {kind}" for kind, total, _held in kind_counts(new))
               if new else "")
            + (f"; {held} of them over its lane's hard ceiling, listed and never dispatched"
               if held else ""))


def _generation_lines(run: Run) -> list[str]:
    """On a reported run: the synthesis generation its report shows, and the one
    `resynthesize` is building, with how many of its units are finished and the budget
    that generation has spent."""
    if _marker(run.rundir) != REPORTED_STAGE:
        return []
    units = run.units()
    lines = []
    published = engine.published_generation(run.rundir, units)
    if published is not None:
        lines.append(f"published synthesis generation: {published}")
    building = engine.building_generation(run.rundir, units)
    if building is None:
        return lines
    members = [unit for unit in units if unit.get("kind") in engine.SYNTHESIS_KINDS
               and engine.synthesis_generation(unit) == building]
    finished = sum(1 for unit in members if run.terminal(unit["id"]))
    lines.append(f"building synthesis generation {building}: {finished} of {len(members)} "
                 f"unit(s) finished"
                 + ("; its publication is part-way, and resynthesize finishes it"
                    if engine.publishing_generation(run.rundir) == building else ""))
    spent, _extended = read_budget(run.rundir / generation_budget_name(building))
    lines.append(f"generation {building} budget spent: {spent / 3600.0:.2f} h")
    return lines


_SUMMARY_COLUMNS = ("landed", "running", "waiting", "failed")
ENDED_UNJUDGED = "ended, awaiting adjudication"


def _unit_progress(run: Run, unit: dict) -> str:
    """Where one unit stands, as one word of the summary. A landed result is ``landed`` and
    a landed error ``failed``; an unfinished unit with a worker out is ``running``, one
    whose worker exited and is not yet judged is :data:`ENDED_UNJUDGED`, one an
    operator has to release is ``held``, and the rest are ``waiting``. A record the host
    would not give up is ``unreadable``, never a guess."""
    unit_id = unit["id"]
    try:
        if unit_id in run.undispatched():
            return "not dispatched"
        record = landed(run.rundir, unit_id)
        if record is not None:
            return "landed" if record.get("publication") == "result" else "failed"
        states = {attempt.state for attempt in run.attempts(unit_id)}
        if RUNNING in states:
            return "running"
        # A status on disk and no disposition yet: the worker has exited and the next
        # adoption pass judges it. Not running, and not yet anything else.
        if DECIDED in states:
            return ENDED_UNJUDGED
        return "held" if run.quarantined(unit_id) else "waiting"
    except DriverError:
        return "unreadable"


def _minutes(seconds: float) -> str:
    return (f"{seconds / 3600.0:.1f} h" if seconds >= 7200.0
            else f"{seconds / 60.0:.1f} min")


def _summary_lines(run: Run, units: Sequence[dict]) -> list[str]:
    """Per kind and lane, how many units landed, are running, are waiting and failed; then
    the verifiers and an estimate of the time they still need.

    **The estimate is a median and nothing more.** It is drawn from the supervisor's own
    elapsed time for each verifier whose result landed, and says how many that is. It
    multiplies by the waves the verifiers still to land need: a verifier is write-capable,
    so at most ``writers`` run across both lanes and at most the smaller of that and its
    lane's ``slots`` on one lane, and the slowest of those bounds sets the count. The
    capacities are the ones the run's last driver recorded, else the adapter's, and the line
    names them. It is printed as an estimate, never a promise."""
    counts: dict[tuple[str, str], dict[str, int]] = {}
    progress: dict[str, str] = {}
    for unit in units:
        where = progress[unit["id"]] = _unit_progress(run, unit)
        row = counts.setdefault((str(unit.get("kind", "?")), str(unit.get("lane", "?"))), {})
        row[where] = row.get(where, 0) + 1
    lines = [f"summary, by kind and lane ({', '.join(_SUMMARY_COLUMNS)}):"]
    for (kind, lane), row in counts.items():
        extra = [f"{row[name]} {name}"
                 for name in (ENDED_UNJUDGED, "held", "not dispatched", "unreadable")
                 if row.get(name)]
        lines.append(f"  {kind} {lane}: "
                     + ", ".join(f"{row.get(name, 0)} {name}" for name in _SUMMARY_COLUMNS)
                     + (f" ({', '.join(extra)})" if extra else ""))
    if any(row.get("held") for row in counts.values()):
        lines.append("  a held unit waits for resolve-unit or resolve-attempt; its line "
                     "below says why")
    verifiers = [unit for unit in units if unit.get("kind") == engine.VERIFIER_KIND]
    if not verifiers:
        lines.append("verifiers: not planned until route runs, so there is no estimate"
                     if _marker(run.rundir) == engine.READING_STAGE
                     else "verifiers: none planned")
        return lines
    done = [unit for unit in verifiers if progress[unit["id"]] == "landed"]
    left = sum(1 for unit in verifiers
               if progress[unit["id"]] in ("running", ENDED_UNJUDGED, "waiting", "held"))
    if not done:
        lines.append(f"verifiers: {len(verifiers)} planned, none landed yet, so there is "
                     f"no estimate")
        return lines
    durations = []
    for unit in done:
        with contextlib.suppress(DriverError):
            record = landed(run.rundir, unit["id"]) or {}
            for attempt in run.attempts(unit["id"]):
                elapsed = (attempt.status or {}).get("elapsed_s")
                if (attempt.name == record.get("attempt")
                        and isinstance(elapsed, (int, float))
                        and not isinstance(elapsed, bool) and elapsed >= 0):
                    durations.append(float(elapsed))
    unknown = sum(1 for unit in verifiers if progress[unit["id"]] == "unreadable")
    head = (f"verifiers: {len(verifiers)} planned, {len(done)} landed, {left} still to "
            f"land" + (f", {unknown} could not be read and are not counted" if unknown
                       else ""))
    # A verifier whose records cannot be read may still be to land, so "nothing left"
    # is only said when every verifier's state is known.
    if not left and unknown:
        lines.append(f"{head}, so whether any is still to land is unknown")
        return lines
    if not left:
        lines.append(f"{head}, so there is nothing to estimate")
        return lines
    if not durations:
        lines.append(f"{head}; none of the landed verifiers recorded how long it took, so "
                     f"there is no estimate")
        return lines
    median = statistics.median(durations)
    # The budget file of the run's own stages; a resynthesis generation runs no verifier.
    # Unreadable, it falls back to the adapter's value rather than losing the estimate.
    writers, slots = None, {}
    with contextlib.suppress(DriverError):
        writers, slots = recorded_capacity(run.rundir / BUDGET_NAME)
    writers = writers or run_writers(run.lanes)[0]
    on_lane: dict[str, int] = {}
    for unit in verifiers:
        if progress[unit["id"]] in ("running", ENDED_UNJUDGED, "waiting", "held"):
            lane = str(unit.get("lane"))
            on_lane[lane] = on_lane.get(lane, 0) + 1
    per_lane = {lane: min(writers, slots.get(lane) or (run.lanes[lane].slots
                                                        if lane in run.lanes else 1))
                for lane in sorted(set(engine.LANES) | set(on_lane))}
    waves = max([-(-left // writers)]
                + [-(-count // per_lane[lane]) for lane, count in on_lane.items()])
    at_once = ("one at a time across both lanes" if writers == 1
               else f"up to {writers} at a time across both lanes, assuming "
                    + " and ".join(f"lane {lane} up to {n}" for lane, n in per_lane.items())
                    + " at a time")
    lines.append(f"{head}; estimate, not a promise: about {_minutes(median * waves)} "
                 f"({waves} x {_minutes(median)}, the median of {len(durations)} landed "
                 f"verifier(s)), because verifiers run {at_once}")
    return lines


def _usage_figures(status: object) -> dict | None:
    """The supervisor's ``usage`` record where its token counts can be added up."""
    usage = status.get("usage") if isinstance(status, dict) else None
    if not isinstance(usage, dict):
        return None
    if all(isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool)
           for key in ("input_tokens", "cached_input_tokens", "output_tokens")):
        return usage
    return None


def _usage_lines(run: Run) -> list[str]:
    """The tokens the run's workers reported, per kind and lane and in total.

    Every attempt that ended is counted, a failed or retried one included, because each was
    paid for. One that reported nothing — stopped at its deadline, or run by a supervisor
    that kept no count — is counted beside the total, never as zero. The same holds for
    cost: a lane whose CLI gives none says so, and the total names how many it covers."""
    rows: dict[tuple[str, str], list[dict | None]] = {}
    for unit in run.units():
        for attempt in run.attempts(unit["id"]):
            if _execution_ended(attempt):
                rows.setdefault((str(unit.get("kind", "?")), str(unit.get("lane", "?"))),
                                []).append(_usage_figures(attempt.status))
    if not rows:
        return []
    attempts = [usage for found in rows.values() for usage in found]
    if not any(attempts):
        return [f"tokens used: not reported by any of {len(attempts)} attempt(s)"]

    def line(label: str, found: Sequence[dict | None]) -> str:
        known = [usage for usage in found if usage is not None]
        silent = len(found) - len(known)
        if not known:
            return f"  {label}: not reported by any of {len(found)} attempt(s)"
        total, cached, output = (sum(usage[key] for usage in known) for key in
                                 ("input_tokens", "cached_input_tokens", "output_tokens"))
        costs = [usage["cost_usd"] for usage in known
                 if isinstance(usage.get("cost_usd"), (int, float))
                 and not isinstance(usage["cost_usd"], bool)]
        cost = ("no cost reported" if not costs
                else f"${sum(costs):,.2f}" + ("" if len(costs) == len(known)
                                              else f" for {len(costs)} of them"))
        return (f"  {label}: {total:,} in ({cached:,} of them cached), {output:,} out, "
                f"{len(known)} attempt(s), {cost}"
                + (f"; {silent} more reported nothing" if silent else ""))

    return (["tokens used, by kind and lane (cost is the worker CLI's own figure, which a "
             "subscription may not bill):"]
            + [line(f"{kind} {lane}", found) for (kind, lane), found in rows.items()]
            + [line("total", attempts)])


def _readable(lines: list[str], what: str, section: Callable[[], list[str]]) -> None:
    """Append one section of `status`, or one line saying ``what`` could not be read.

    **Each section stands alone**, because `status` is what an operator reaches for when a
    run looks wrong, and the record that is wrong is the likeliest one to refuse a read.
    One refusal ending the whole report would hide every part that could be read."""
    try:
        lines += section()
    except (DriverError, engine.ReviewPanelError) as exc:
        lines.append(f"{what} could not be read: {exc}")


def _unit_lines(run: Run, unit: dict, protected: list[str],
                evidence: list[str]) -> list[str]:
    """One unit's line and one line per attempt; ``protected`` and ``evidence`` collect
    the working directories it keeps."""
    unit_id = unit["id"]
    attempts = run.attempts(unit_id)
    record = landed(run.rundir, unit_id)
    where = (f"landed {record['publication']} from {record['attempt']}" if record
             else UNDISPATCHED_STATUS if unit_id in run.undispatched()
             else (run.quarantined(unit_id) or "open"))
    lines = [f"  {unit_id} [{unit.get('kind')}/{unit.get('lane')}] {where}"]
    for attempt in attempts:
        outcome = (attempt.disposition or {}).get("outcome", "")
        lines.append(f"    {attempt.name}: {attempt.state}"
                     + (f" ({outcome})" if outcome else ""))
        if record is not None and not _execution_ended(attempt):
            protected.append(f"{unit_id} {attempt.name}")
        token = (attempt.argv or {}).get("token")
        if (record is not None and record.get("attempt") == attempt.name
                and isinstance(token, str) and token
                and _is_directory(run.rundir / "work" / token)
                and keeps_evidence(attempt)):
            evidence.append(f"{unit_id} {attempt.name} -> work/{token}")
    return lines


def incomplete_line(unfinished: int | None, when: str, *,
                    generation: int | None = None) -> str:
    """The closing line of every run that stops before its report: what is missing and how
    to get it. ``unfinished`` is left out where the stop came before anyone counted. A
    stopped ``generation`` of a reported run leaves the earlier report in place."""
    counted = ("" if unfinished is None
               else f"{unfinished} unit(s) of this round have no answer, and ")
    missing = ("no report or fix brief has been written" if generation is None
               else f"synthesis generation {generation} is not published; the report and "
                    f"fix brief on disk are the earlier generation's")
    return (f"the review is incomplete: {counted}{missing}. To finish it, run the same "
            f"command again {when}")


def _pause_lines(run: Run) -> list[str]:
    lines = []
    for account, state in sorted(run.providers().items()):
        if state.paused:
            lines.append(f"provider {account} is paused at generation {state.generation}: "
                         f"{state.paused}")
        if state.drain:
            lines.append(f"provider {account} stops this run: {state.drain}")
    return lines


def _silent_lines(run: Run) -> list[str]:
    """The pauses a restart has not yet launched past. An attempt in the generation the pause
    reopened shows a corrected command is running, so naming the pause then would send an
    operator to stop a healthy run."""
    launched_since = {_reply_key(attempt) for unit in run.units()
                      for attempt in run.attempts(unit["id"])}
    return [f"lane {lane}'s {mode} command paused in reply generation {generation}: "
            f"{len(found)} attempts with no reply and no answer accepted, charged nothing"
            for (lane, mode, generation), found in sorted(run.silent().items())
            if generation == run.reply_generation(lane, mode) - 1
            and (lane, mode, generation + 1) not in launched_since]


def _dropped_lines(run: Run) -> list[str]:
    """What the retention cap removed. Read from the run's own record rather than derived,
    because a deleted copy leaves nothing to derive it from — which is the whole reason the
    record exists."""
    record = _read_json(run.rundir / engine.DISPATCH_DIR / COPIES_RECORD_NAME)
    dropped = record.get("dropped") if isinstance(record, dict) else None
    return [f"dropped over the retention cap: {entry.get('unit')} {entry.get('attempt')} "
            f"({entry.get('severity')}, {entry.get('bytes')} bytes) at {entry.get('at')}"
            for entry in (dropped if isinstance(dropped, list) else [])
            if isinstance(entry, dict)]


def status_report(run: Run) -> str:
    """What the run directory says, and nothing else. Read-only by construction."""
    lines = [f"run directory: {run.rundir}"]
    _readable(lines, "the stage", lambda: [f"stage: {_marker(run.rundir)}"])
    lines.append("budget spent: unknown, " + run.budget_unreadable if run.budget_unreadable
                 else f"budget spent: {run.spent() / 3600.0:.2f} h")
    # Named here as well as at startup: an operator reaching for `status` is usually
    # deciding whether to stop the run, and this is the path that does it.
    lines.append(f"to stop a run in this directory: create {run.drain_flag}")
    try:
        units = run.units()
    except DriverError as exc:
        lines.append(f"the unit listing could not be read, so unit counts are unknown: "
                     f"{exc}")
        units = None
    if units is not None:
        lines += _summary_lines(run, units)
        _readable(lines, "the tokens used", lambda: _usage_lines(run))
    _readable(lines, "the synthesis generations", lambda: _generation_lines(run))
    if units is not None:
        lines.append("units planned, by kind:")
        lines += [f"  {kind}: {total} unit(s)"
                  + (f", {held} of them over its lane's hard ceiling and never dispatched"
                     if held else "")
                  for kind, total, held in kind_counts(units)]
        _readable(lines, "provider pauses", lambda: _pause_lines(run))
        _readable(lines, "lane pauses", lambda: _silent_lines(run))
    protected: list[str] = []
    evidence: list[str] = []
    for unit in units or ():
        _readable(lines, f"  {unit['id']} [{unit.get('kind')}/{unit.get('lane')}]",
                  lambda unit=unit: _unit_lines(run, unit, protected, evidence))
    if protected:
        lines.append("protected working directories, kept because their execution cannot "
                     "be shown to have ended: " + ", ".join(protected))
    if evidence:
        lines.append("working copies kept because the verdict they landed names a run that "
                     "was executed: " + ", ".join(evidence))
    _readable(lines, "the retention record", lambda: _dropped_lines(run))
    _readable(lines, "the disk headroom",
              lambda: [f"no write-capable unit can be claimed: {short}"
                       for short in [run.headroom()] if short])
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
ACCEPT_ONE_MODEL = "--accept-one-model"


def default_supervisor() -> Path:
    """``review_runner.py``, in the sibling skill directory the pack installs beside this
    one. Overridable, because a host may install the two elsewhere."""
    return _HERE.parent / "diff-review" / "review_runner.py"


def _dispatch_options(parser: argparse.ArgumentParser) -> None:
    """The options of every command that dispatches: the supervisor's, and the budget's."""
    parser.add_argument("--grace", type=float, default=GRACE_DEFAULT,
                        help="seconds past an attempt's own deadline before its outcome is "
                             "called unprovable (default 120). It authorizes nothing")
    parser.add_argument("--poll", type=float, default=2.0, help=argparse.SUPPRESS)
    parser.add_argument("--max-hours", type=float, default=None,
                        help="stop claiming once this much driver uptime has accumulated "
                             "across restarts (for resynthesize, since that generation began)")
    parser.add_argument("--extend", type=float, default=None,
                        help="let the run use this many hours beyond --max-hours. Absolute, "
                             "not added per invocation: the same command run again grants "
                             "nothing more, and asking for more is a larger number")
    parser.add_argument("--supervisor", default=None,
                        help="path to review_runner.py (default: the sibling skill's)")
    parser.add_argument("--probe-backoff", type=float, default=PROBE_BACKOFF_DEFAULT,
                        help="seconds between probes of a paused provider (default 60). One "
                             "probe at a time, and three that answer nothing end the run")
    parser.add_argument("--max-capture-bytes", type=int, default=MAX_CAPTURE_BYTES_DEFAULT,
                        help="what one attempt may make the supervisor hold, per retained "
                             "representation. A reply larger than this loses its front, and a "
                             "reply whose closing object itself was cut is infrastructure "
                             "rather than the unit's answer")
    parser.add_argument("--keep-repro-bytes", type=int, default=KEEP_REPRO_BYTES_DEFAULT,
                        help="how much of the working copies whose verdicts name a run that "
                             "was executed to keep (default 4 GiB; 0 keeps them all). Over "
                             "it, copies are dropped highest-severity-last and every one is "
                             "named in the run's record. A copy whose worker cannot be shown "
                             "to have stopped is never dropped and never counted")
    parser.add_argument("--disk-floor-bytes", type=int, default=DISK_FLOOR_DEFAULT,
                        help="free space held back on the run's volume (default 256 MiB). "
                             "Below it no write-capable unit is claimed; none is failed")
    parser.add_argument("--untrusted", action="store_true",
                        help="run no code from the reviewed tree: every worker is a Claude "
                             "session that can only read and search or a Codex session its "
                             "sandbox holds to reading, no capability probe, "
                             "no reproduction. Each lane gives a read_only command and no "
                             "write_capable one. Pinned when the run is planned, so every "
                             "resume must pass it too")
    parser.add_argument(ACCEPT_ONE_MODEL, action="store_true",
                        help="with --untrusted: carry on with Claude in both lanes where this "
                             "machine cannot confine Codex. Without it such a run stops "
                             "before it starts. Pass it to every resume too")
    parser.add_argument("--slots", type=int, default=None,
                        help="how many workers each lane runs at once, for this invocation, "
                             "in place of the adapter's `slots`. The right number is the "
                             "account's rate limit and this machine's memory")
    parser.add_argument("--writers", type=int, default=None,
                        help="how many write-capable units run at once across both lanes, "
                             "for this invocation, in place of the adapter's `writers`. More "
                             "than 1 is your claim that the tree's builds and runs do not "
                             "collide over ports, caches or credentials")
    parser.add_argument("--build-margin-bytes", type=int, default=BUILD_MARGIN_DEFAULT,
                        help="room reserved for what a build puts in a working copy, beyond "
                             "the copy itself (default 256 MiB)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description="Drive one review-panel run: plan, dispatch, land, report.")
    sub = parser.add_subparsers(dest="command", required=True,
                                metavar="{run,resynthesize,status,resolve-attempt,"
                                        "resolve-unit,pr-job}")
    run = sub.add_parser("run", help="plan or resume a run and carry it to a report")
    run.add_argument("--job", help="the job file to plan from; required for a new run")
    run.add_argument("--rundir", required=True, help="the run directory")
    run.add_argument("--adapter", required=True, help="the adapter config")
    run.add_argument("--go", action="store_true",
                     help="dispatch. Without it the run is planned, the preview printed, "
                          "and nothing is spawned. To stop a run that is going, create "
                          "the drain file this prints at startup — <rundir>.drain, for the "
                          "--rundir you gave and for its canonical spelling: it stops "
                          "claiming, lets what is running finish and exits resumable, on "
                          "every platform, and at any point in the run. SIGTERM does the "
                          "same where signals are delivered, but only once dispatch has "
                          "begun: during planning no handler is installed yet, so it "
                          "still ends the process. The file is the one that always works")
    _dispatch_options(run)
    again = sub.add_parser(
        "resynthesize",
        help="write a reported run's synthesis again, as a later generation published over "
             "its report; run again to resume one an earlier call left unpublished")
    again.add_argument("rundir")
    again.add_argument("--adapter", required=True,
                       help="the adapter config; its synthesis limits are what the new "
                            "generation is planned under, and it may differ from the run's")
    _dispatch_options(again)
    status = sub.add_parser("status", help="print what the run directory says; writes "
                                           "nothing")
    status.add_argument("rundir")
    status.add_argument("--grace", type=float, default=GRACE_DEFAULT)
    status.add_argument("--adapter", default=None, help=argparse.SUPPRESS)
    ra = sub.add_parser("resolve-attempt",
                        help="record an operator's judgment on one attempt")
    ra.add_argument("rundir")
    ra.add_argument("unit")
    ra.add_argument("attempt")
    group = ra.add_mutually_exclusive_group(required=True)
    group.add_argument("--retry", action="store_true")
    group.add_argument("--fail", action="store_true")
    ra.add_argument("--reason", required=True)
    ra.add_argument("--grace", type=float, default=GRACE_DEFAULT,
                    help="the same grace the run reads attempt states with (default 120)")
    ra.add_argument("--stopped-confirmed", action="store_true",
                    help="your attestation that the old supervisor and its worker are "
                         "gone. --retry requires it")
    ru = sub.add_parser("resolve-unit", help="grant a unit more launches, or fail it")
    ru.add_argument("rundir")
    ru.add_argument("unit")
    # Mutually exclusive and required, so a command asking for both a grant and a failure is
    # a usage error rather than a silent choice between them.
    what = ru.add_mutually_exclusive_group(required=True)
    what.add_argument("--grant-launches", type=int, default=None)
    what.add_argument("--fail", action="store_true")
    ru.add_argument("--reason", required=True)
    ru.add_argument("--grace", type=float, default=GRACE_DEFAULT,
                    help="the same grace the run reads attempt states with (default 120)")
    ru.add_argument("--stopped-confirmed", action="store_true",
                    help="your attestation that the old supervisor and its worker are "
                         "gone. --fail requires it while the unit has an attempt nobody "
                         "can account for, and then fails that attempt too")
    pr = sub.add_parser("pr-job", help="write a job that reviews one change: the files it "
                                       "touched and the files that call what it touched")
    pr.add_argument("--root", required=True,
                    help="absolute path of a git checkout at the head commit, with nothing "
                         "uncommitted")
    pr.add_argument("--base", required=True, help="the base commit or branch tip; the change is read from "
                         "where the head forked from it")
    pr.add_argument("--head", required=True, help="the head commit, checked out at --root")
    pr.add_argument("--out", required=True, help="where to write the job file; "
                                                 "job-notes.json and the scope record go "
                                                 "beside it")
    pr.add_argument("--max-callers", type=int, default=PR_MAX_CALLERS_DEFAULT,
                    help=f"most files assigned for calling what the change touched "
                         f"(default {PR_MAX_CALLERS_DEFAULT}); the rest are named in the "
                         f"scope record")
    pr.add_argument("--problem-extra", default=None,
                    help="a text file appended to the problem statement, such as the "
                         "change's own description")
    pr.add_argument("--assign-callers", action="store_true",
                    help="assign the caller files to readers; by default they go in "
                         "support, in the tree and assigned to nobody")
    pr.add_argument("--coverage", action="store_true",
                    help="ask the coverage question (auditors); off by default in PR mode")
    pr.add_argument("--execution", action="store_true",
                    help="let workers run code: the capability probe and write-capable "
                         "verifiers; off by default in PR mode, so every verdict is a "
                         "reading and verifiers run in parallel; refused without "
                         "--trusted, because an untrusted job runs no code")
    pr.add_argument("--grouping", choices=engine.GROUPING_MODES, default=engine.GROUPING_CODE,
                    help="how candidates become sites: code (default in PR mode) merges "
                         "only exact duplicates and runs no merge round; model runs the "
                         "clusterer, merger and merge checker")
    pr.add_argument("--trusted", action="store_true",
                    help="the change is code you trust, such as your own branch. Without it "
                         "the job runs only with run --untrusted, because a change under "
                         "review is usually someone else's")
    return parser


_SUBCOMMANDS = ("run", "resynthesize", "status", "resolve-attempt", "resolve-unit", "pr-job")


def _with_default_subcommand(argv: Sequence[str]) -> list[str]:
    """Let ``--job ... --rundir ... --adapter ... --go`` mean ``run``.

    The operator surface is four verbs, and ``run`` is the one nobody should have to type:
    the whole point of this program is that one command does a review. A leading flag is
    unambiguous — no verb starts with a dash — so the verb is filled in rather than
    demanded.
    """
    argv = list(argv)
    if argv and argv[0] not in _SUBCOMMANDS and argv[0] not in ("-h", "--help"):
        return ["run", *argv]
    return argv


# Where the user's backends file is, when not in its default place. Read by the supervisor,
# never by this driver.
BACKENDS_ENV_VAR = "PORTABLE_AGENT_SKILLS_BACKENDS"


def _pin_backends_path() -> None:
    """Make a relative backends-file override absolute, against the directory the driver was
    started in. The preflight reads the file from here and every worker's supervisor starts in
    the run directory, so a relative path left as it is would name two different files."""
    override = os.environ.get(BACKENDS_ENV_VAR)
    if override and not os.path.isabs(override):
        os.environ[BACKENDS_ENV_VAR] = os.path.abspath(override)


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, TypeError, ValueError, OSError):
            pass
    engine.require_python(3, 10)
    _pin_backends_path()
    args = build_parser().parse_args(
        _with_default_subcommand(sys.argv[1:] if argv is None else argv))
    try:
        if args.command == "pr-job":
            return _command_pr_job(args)
        return _dispatch(args)
    except RunPaused as exc:
        # **Not a refusal, and the exit code is how a caller tells them apart.** A refusal
        # says this run cannot be continued; this says the host would not do something and
        # nothing was decided from it. Caught here as well as in the loop, because the same
        # faults reach bootstrap, `status` and the operator commands, which have no loop.
        sys.stderr.write(f"{_PROG}: {exc}\n"
                         f"{_PROG}: nothing was decided from it; put right what the host "
                         f"refused and run the same command again\n")
        return EXIT_STOPPED
    except DriverError as exc:
        sys.stderr.write(f"{_PROG}: {exc}\n")
        return EXIT_REFUSED
    except engine.ReviewPanelError as exc:
        sys.stderr.write(f"{_PROG}: {exc}\n")
        return EXIT_REFUSED


def _dispatch(args: argparse.Namespace) -> int:
    # Resolved, not merely made absolute: the lock's name is derived from this, and two
    # spellings of one directory must not yield two locks. See :func:`_canonical`.
    rundir = _canonical(Path(args.rundir), "run directory")
    if args.command == "run":
        # The lock is the run directory's SIBLING, so it needs the parent to exist -- and
        # bootstrap, which makes the run directory, runs under the lock. So the parent is
        # created here, before the lock is opened, and a fresh `--rundir reviews/run1` with
        # no `reviews/` yet can start. Made here, for `run` only: `status` and the resolve
        # commands describe a run that exists, and should not leave a directory behind when
        # it does not.
        try:
            rundir.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DriverError(f"cannot create {rundir.parent} for the run directory: {exc}") from exc
    lock = RunLock(rundir.with_name(rundir.name + LOCK_SUFFIX))
    if args.command == "run":
        return _command_run(args, rundir, lock)
    if args.command == "resynthesize":
        return _command_resynthesize(args, rundir, lock)
    if args.command == "status":
        # **`status` does not take the lock, and that is deliberate.** It writes nothing, and
        # the moment an operator most wants it is while a run is going — which is exactly
        # when the lock is held. A status that refused then would answer only about runs
        # nobody is working on. What it costs is that a long listing can be read while the
        # driver is writing into it, so a line or two may be a moment stale; every other
        # command here takes the lock, because every other command writes.
        run = Run(rundir, load_adapter_config(args.adapter) if args.adapter
                  else _placeholder_lanes(rundir), default_supervisor(), grace=args.grace,
                  given=Path(args.rundir).absolute(), tolerate_unreadable_budget=True)
        sys.stdout.write(status_report(run))
        return EXIT_OK
    with lock:
        if args.command == "resolve-attempt":
            sys.stdout.write(resolve_attempt(
                rundir, args.unit, args.attempt,
                action="retry" if args.retry else "fail", reason=args.reason,
                stopped_confirmed=args.stopped_confirmed, grace=args.grace) + "\n")
            return EXIT_OK
        sys.stdout.write(resolve_unit(rundir, args.unit, grant=args.grant_launches,
                                      fail=args.fail, reason=args.reason,
                                      stopped_confirmed=args.stopped_confirmed,
                                      grace=args.grace) + "\n")
        return EXIT_OK


# --------------------------------------------------------------------------- #
# PR mode: a job scoped to one change
# --------------------------------------------------------------------------- #

PR_MAX_CALLERS_DEFAULT = 20
PR_MAX_NAMES = 40
PR_DEFAULT_LENSES = ("bottom-up from the code", "top-down from the contract")
PR_SCOPE_SUFFIX = ".pr-scope.json"

# What declares a function, method, class or type in the languages a change is likely to
# be in. Each pattern's first group is the name. Matched against the text of a changed line
# and of a hunk header, which git fills with the enclosing definition. A miss costs a caller
# file that is then not assigned, and the report lists it with every file the job left out.
_DEFINITION_PATTERNS = tuple(re.compile(p) for p in (
    r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)",
    r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:data\s+|sealed\s+|open\s+)?"
    r"(?:class|interface|struct|enum|trait|record|object|protocol)\s+([A-Za-z_$][\w$]*)",
    r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(",
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?"
    r"(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)",
    r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)",
    r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b",
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?fn\s+([A-Za-z_]\w*)",
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|async|"
    r"final|sealed|partial|extern|unsafe|inline|suspend|open)\s+)*fun\s+"
    r"(?:<[^>]*>\s*)?(?:[\w.]+\.)?([A-Za-z_]\w*)\s*\(",
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|async|"
    r"final|sealed|partial|extern|unsafe|synchronized)\s+)+[\w<>\[\],.?]+(?:\s+[\w<>\[\],.?]+)*"
    r"\s+([A-Za-z_]\w*)\s*\(",
))

# Names too common to say which code depends on the change: every file mentions them.
_PR_COMMON_NAMES = frozenset({
    "main", "init", "test", "setup", "teardown", "update", "render", "handle", "handler",
    "value", "values", "data", "name", "type", "index", "start", "stop", "close", "open",
    "read", "write", "load", "save", "parse", "build", "create", "delete", "remove",
    "apply", "call", "execute", "process", "result", "error", "errors", "config",
    "options", "props", "state", "self", "this", "constructor", "toString", "equals",
    "hashCode", "String", "Error", "Object", "default", "function", "return", "async",
    "await", "class", "struct", "interface", "public", "private", "static", "string",
})

_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def _git_text(root: Path, *argv: str) -> str:
    """Run git in ``root`` and return what it printed; a failure is refused by name.

    Through the engine's argv and environment, which keep the repository's config from
    starting a program such as an fsmonitor hook: the checkout is usually someone else's
    change, and this runs before any run is untrusted."""
    try:
        done = subprocess.run(engine._git_argv(root, *argv), capture_output=True,
                              stdin=subprocess.DEVNULL, env=engine._git_environment())
    except OSError as exc:
        raise DriverError(f"cannot run git: {exc}") from exc
    if done.returncode != 0:
        raise DriverError(f"git {' '.join(argv[:2])} failed in {root}: "
                          f"{done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout.decode("utf-8", "replace")


def _blob_id(data: bytes, algorithm: str) -> str:
    """The id git gives ``data`` as a blob, computed here so no git program reads the file."""
    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest()


def _refuse_files_unlike_the_head(root: Path, head: str, paths: list[str]) -> None:
    """Refuse an untrusted job whose files differ from the head commit's.

    ``git status`` would answer this, but it runs any clean filter the repository's config
    names, so the bytes are hashed here instead. The workers are told the tree is the head,
    so a file edited since would be reviewed under that name, at line numbers that point
    elsewhere. A file that differs only by CRLF line endings is the head's: its code and
    its line numbers are the head's, and which checkouts git writes with CRLF depends on
    settings this does not reimplement."""
    ids: dict[str, str] = {}
    for entry in _git_text(root, "ls-tree", "-r", "-z", head).split("\0"):
        meta, _, path = entry.partition("\t")
        if path:
            ids[path] = meta.split()[2]
    algorithm = "sha256" if len(head) == 64 else "sha1"
    unlike = []
    for path in paths:
        try:
            data = (root / path).read_bytes()
        except OSError as exc:
            raise DriverError(f"cannot read {path} to compare it with the head: {exc}") from exc
        if ids.get(path) not in (_blob_id(data, algorithm),
                                 _blob_id(data.replace(b"\r\n", b"\n"), algorithm)):
            unlike.append(path)
    if unlike:
        raise DriverError(
            f"{', '.join(unlike[:5])}{' and others' if len(unlike) > 5 else ''} in {root} "
            f"differ from the head commit {head}: an uncommitted change, or a conversion the "
            f"repository's config applies. The review reads the working tree, so check out "
            f"the head with nothing changed, or pass --trusted for code you trust")


def definition_names(text: str) -> list[str]:
    """The names a line of source declares, by :data:`_DEFINITION_PATTERNS`."""
    names = []
    for pattern in _DEFINITION_PATTERNS:
        for match in pattern.finditer(text):
            name = match.group(1)
            if name and name not in names:
                names.append(name)
    return names


def _useful_name(name: str) -> bool:
    return len(name) >= 4 and name not in _PR_COMMON_NAMES and not name.isdigit()


def change_scope(root: Path, base: str, head: str,
                 max_callers: int = PR_MAX_CALLERS_DEFAULT, *, untrusted: bool = False) -> dict:
    """What a PR-mode job reads, worked out from git alone: the files the change touched
    (with the head-side line ranges it touched), the files it deleted, the names of the
    functions and classes it touched, and the files that mention one of those names.

    The checkout must be at ``head`` with nothing uncommitted, because the snapshot is the
    working tree: line ranges computed for one tree and read against another point at the
    wrong code. ``untrusted`` asks that of the files the review reads by hashing them, since
    ``status`` runs any clean filter the repository's config names."""
    head_sha = _git_text(root, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
    given_sha = _git_text(root, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    # From where the head forked, as `base...head` reads: a base branch that moved on since
    # the fork would otherwise put its own later changes in the review as the change's.
    base_sha = _git_text(root, "merge-base", given_sha, head_sha).strip()
    checked_out = _git_text(root, "rev-parse", "HEAD").strip()
    if checked_out != head_sha:
        raise DriverError(f"{root} is at {checked_out}, not at the head {head_sha}; check "
                          f"out the head first, since the review reads the working tree")
    if not untrusted and _git_text(root, "status", "--porcelain",
                                   "--untracked-files=no").strip():
        raise DriverError(f"{root} has uncommitted changes to tracked files; the review "
                          f"reads the working tree, so it must be the head as committed")
    # git reports paths from the top of the repository, and the job's paths are relative
    # to root, so the two must be the same directory.
    top = Path(_git_text(root, "rev-parse", "--show-toplevel").strip())
    if _resolved(top) != _resolved(root):
        raise DriverError(f"--root must be the top of the repository ({top}), because "
                          f"git names changed files from there")
    # Mode per tracked path: a submodule (160000) or a symlink (120000) is not a file a
    # reader can be assigned, and the engine refuses it in `files`.
    modes: dict[str, str] = {}
    for entry in _git_text(root, "ls-files", "-s", "-z").split("\0"):
        meta, _, path = entry.partition("\t")
        if path:
            modes[path] = meta.split(" ", 1)[0]
    tracked = set(modes)
    unassignable: dict[str, str] = {}
    claimed_case: dict[str, str] = {}

    def assignable(path: str) -> bool:
        if modes.get(path) in ("160000", "120000"):
            unassignable[path] = ("a submodule" if modes[path] == "160000"
                                  else "a symbolic link")
            return False
        # A sparse checkout can track a file it does not hold, and the review reads files.
        try:
            present = (root / path).is_file()
        except (UnicodeError, ValueError):
            # A name this host's file system encoding cannot spell, as under the C locale.
            unassignable[path] = "the name cannot be spelled in this host's file encoding"
            return False
        if not present:
            unassignable[path] = "not in the working tree"
            return False
        # The engine refuses two paths that differ only by case: the first one listed
        # (changed files come first) stays.
        folded = path.casefold()
        if folded in claimed_case and claimed_case[folded] != path:
            unassignable[path] = f"differs only by case from {claimed_case[folded]!r}"
            return False
        if any(ord(char) < 32 or ord(char) == 127 for char in path):
            unassignable[path] = "the name holds a control character"
            return False
        try:
            normalized = engine.normalize_path(path, "files")
        except engine.ReviewPanelError as exc:
            unassignable[path] = str(exc)
            return False
        # A backslash is read as a separator, so the job would name another path.
        if normalized != path:
            unassignable[path] = f"the job format reads it as {normalized!r}"
            return False
        claimed_case[folded] = path
        return True
    changed: dict[str, list[str]] = {}
    deleted: list[str] = []
    binary: list[str] = []
    # `--no-textconv` on both diffs: a converted text counts its own lines, not the file's.
    fields = _git_text(root, "diff", "--numstat", "--no-renames", "--no-textconv", "-z",
                       base_sha, head_sha).split("\0")
    for field in fields:
        parts = field.split("\t", 2)
        if len(parts) != 3:
            continue
        added, removed, path = parts
        if path not in tracked:
            # Named in every worker's prompt, so a name that could add a line is left out.
            if any(ord(char) < 32 or ord(char) == 127 for char in path):
                unassignable[path] = "deleted, and the name holds a control character"
            else:
                deleted.append(path)
        elif added == "-" and removed == "-":
            binary.append(path)
        elif assignable(path):
            changed[path] = []
    names: list[str] = []
    # One diff per file, so no header is ever parsed for a path: git quotes, escapes and
    # prefixes header paths by configuration, and a path read wrong loses its ranges. A
    # deleted file is read too, since code that called what it removed now breaks.
    for path in list(changed) + deleted:
        text = _git_text(root, "-c", "diff.noprefix=false", "diff", "-U0", "--no-renames",
                         "--no-color", "--no-ext-diff", "--no-textconv", base_sha, head_sha,
                         "--",
                         f":(literal){path}")
        in_hunks = False
        for line in text.splitlines():
            match = _HUNK_HEADER.match(line)
            if match:
                in_hunks = True
                start, count = int(match.group(1)), int(match.group(2) or "1")
                if path in changed:
                    changed[path].append(f"{start}-{start + count - 1}" if count > 1
                                         else str(start) if count == 1
                                         else f"lines removed after {start}")
                found = definition_names(match.group(3))
            elif in_hunks and line[:1] in "+-":
                found = definition_names(line[1:])
            else:
                found = []
            for name in found:
                if _useful_name(name) and name not in names:
                    names.append(name)
    searched = names[:PR_MAX_NAMES]
    mentions: dict[str, int] = {}
    if searched:
        argv = ["grep", "-I", "-w", "-F", "-z", "--count", "--no-color"]
        for name in searched:
            argv += ["-e", name]
        try:
            done = subprocess.run(engine._git_argv(root, *argv), capture_output=True,
                                  stdin=subprocess.DEVNULL, env=engine._git_environment())
        except OSError as exc:
            raise DriverError(f"cannot run git: {exc}") from exc
        # git grep exits 1 when nothing matches, which is an answer, not a failure.
        if done.returncode not in (0, 1):
            raise DriverError(f"git grep failed in {root}: "
                              f"{done.stderr.decode('utf-8', 'replace').strip()}")
        # `path NUL count LF`, repeated. Split on NUL first: a path may hold a newline,
        # and a count never does.
        parts = done.stdout.decode("utf-8", "replace").split("\0")
        path = parts[0]
        for part in parts[1:]:
            count, _, following = part.partition("\n")
            if path and count.isdigit() and path not in changed \
                    and path not in deleted and assignable(path):
                mentions[path] = int(count)
            path = following
    ranked = sorted(mentions, key=lambda path: (-mentions[path], path))
    if untrusted:
        _refuse_files_unlike_the_head(root, head_sha, [*changed, *ranked[:max_callers]])
    return {"base": base_sha, "base_given": given_sha, "head": head_sha,
            "changed": {path: changed[path] for path in sorted(changed)},
            "deleted": sorted(deleted), "binary": sorted(binary),
            "not_assignable": dict(sorted(unassignable.items())),
            "names": searched, "names_not_searched": names[PR_MAX_NAMES:],
            "callers": ranked[:max_callers], "callers_over_cap": ranked[max_callers:]}


def pr_problem(scope: dict, extra: str = "", assign_callers: bool = False) -> str:
    """The problem statement of a PR-mode job: which change, where it touched, and why the
    other files are there. It names lines and files and quotes no code."""
    lines = [f"Review one change to this repository: from base commit {scope['base']} to "
             f"head commit {scope['head']}. The tree you read is the head. Look for defects "
             f"the change introduces or exposes, in the lines it touched and in code that "
             f"depends on them.", "",
             "Files the change touched, with the line ranges it touched at the head:"]
    lines += [f"- {path}: {', '.join(ranges) if ranges else 'no line ranges'}"
              for path, ranges in scope["changed"].items()]
    if scope["deleted"]:
        lines += ["", "Files the change deleted (not in the tree you read):"]
        lines += [f"- {path}" for path in scope["deleted"]]
    if scope["callers"] and assign_callers:
        lines += ["", "Files the change did not touch that mention a function or class it "
                      "touched by name, included so their use of it can be checked:"]
        lines += [f"- {path}" for path in scope["callers"]]
    elif scope["callers"]:
        lines += ["", "Files the change did not touch that mention a function or class it "
                      "touched by name. They are in the tree beside the change and nobody is "
                      "assigned them: open one when you need to check how the change is "
                      "used. Where the change breaks one, report it at the changed lines "
                      "that cause it and name the caller file and line in the failure, since "
                      "a finding located in an unassigned file is not kept:"]
        lines += [f"- {path}" for path in scope["callers"]]
    if extra.strip():
        lines += ["", extra.strip()]
    return "\n".join(lines) + "\n"


def write_pr_job(root: Path, base: str, head: str, out: Path, *,
                 max_callers: int = PR_MAX_CALLERS_DEFAULT, extra: str = "",
                 assign_callers: bool = False, coverage: bool = False,
                 execution: bool = False, grouping: str = engine.GROUPING_CODE,
                 trusted: bool = False) -> dict:
    """Write a file-mode job for one change at ``out``, with ``job-notes.json`` and the
    scope record beside it. Returns the scope.

    **Fast by default, because a PR review is wanted in minutes.** The caller files, assigned
    whole, turn a small change into several large areas and make the read round the slowest;
    auditors, the probe, write-capable verifiers and the merge rounds add most of the rest of
    the run's time. So by default the
    callers go in ``support`` (in the tree, assigned to nobody), the coverage question is
    off, no code runs and the engine groups only exact duplicates. Each has a flag to put
    it back.

    **Untrusted unless told otherwise**, because a change under review is usually another
    person's, and a worker started in its checkout loads the hooks and settings it carries.
    The job says so and ``plan`` refuses it without ``--untrusted``; ``trusted`` leaves the
    key out."""
    if not root.is_absolute():
        raise DriverError("--root must be an absolute path")
    scope = change_scope(root, base, head, max_callers, untrusted=not trusted)
    files = sorted(scope["changed"]) + (scope["callers"] if assign_callers else [])
    if not files:
        raise DriverError(f"the change from {scope['base']} to {scope['head']} leaves no "
                          f"text file to read: it only deletes files or changes binary ones")
    job = {"problem": pr_problem(scope, extra, assign_callers), "root": str(root),
           "exclude": [], "partition": "file", "lenses": list(PR_DEFAULT_LENSES),
           "files": files,
           **({"support": list(scope["callers"])}
              if scope["callers"] and not assign_callers else {}),
           **({} if coverage else {"coverage": False}),
           **({} if execution else {"execution": False}),
           **({"grouping": grouping} if grouping != "model" else {}),
           **({} if trusted else {"untrusted": True})}
    out.parent.mkdir(parents=True, exist_ok=True)
    _write_json(out, job)
    notes = {"root": "stated", "exclude": "defaulted", "partition": "defaulted",
             "lenses": "defaulted", "files": "stated"}
    if "support" in job:
        notes["support"] = "stated"
    if "coverage" in job:
        notes["coverage"] = "defaulted"
    _write_json(out.parent / "job-notes.json", notes)
    _write_json(out.with_name(out.stem + PR_SCOPE_SUFFIX), scope)
    return scope


def _command_pr_job(args: argparse.Namespace) -> int:
    if args.max_callers < 0:
        raise DriverError("--max-callers cannot be negative")
    # An untrusted job runs no code whatever its execution key says, so the flag alone
    # would write a job that quietly ignores it.
    if args.execution and not args.trusted:
        raise DriverError("--execution needs --trusted: an untrusted job runs no code")
    extra = ""
    if args.problem_extra:
        try:
            extra = Path(args.problem_extra).read_text(encoding="utf-8")
        except OSError as exc:
            raise DriverError(f"cannot read {args.problem_extra}: {exc}") from exc
    out = Path(args.out).absolute()
    scope = write_pr_job(Path(args.root), args.base, args.head, out,
                         max_callers=args.max_callers, extra=extra,
                         assign_callers=args.assign_callers, coverage=args.coverage,
                         execution=args.execution, grouping=args.grouping,
                         trusted=args.trusted)
    sys.stdout.write(f"wrote {out}: {len(scope['changed'])} changed file(s), "
                     f"{len(scope['callers'])} caller file(s) "
                     f"{'assigned' if args.assign_callers else 'in support, unassigned'}"
                     + (f", {len(scope['callers_over_cap'])} more over --max-callers"
                        if scope["callers_over_cap"] else "") + "\n"
                     + ("" if args.trusted else
                        "the job runs only with run --untrusted; pass --trusted to pr-job "
                        "for code you trust\n"))
    return EXIT_OK


def _placeholder_lanes(rundir: Path | None = None) -> dict[str, LaneSpec]:
    """A configuration `status` can be constructed with. It reads the run directory and
    spawns nothing, so the commands it would have rendered are not its business.

    **The `writers` the run was driven with, where its budget file records one**: the disk
    headroom check owes room to every writer still running only above one, and a default
    of one would leave out the warning the driver itself acts on. The newest resynthesis
    generation's budget file wins, because a resynthesis runs only once the run is over."""
    writers = None
    if rundir is not None:
        generations = []
        with contextlib.suppress(OSError):
            for path in rundir.glob("budget-g*.json"):
                match = re.fullmatch(r"budget-g(\d+)\.json", path.name)
                if match:
                    generations.append(int(match.group(1)))
        for name in [generation_budget_name(n) for n in sorted(generations, reverse=True)]\
                + [BUDGET_NAME]:
            with contextlib.suppress(DriverError):
                writers, _slots = recorded_capacity(rundir / name)
            if writers:
                break
    mode = ModeSpec(command=("⟪prompt⟫",), permission="not read here",
                    result_mode="stream-transcript", idle=900.0, deadline=3600.0)
    return {lane: LaneSpec(runtime="", model="", account="", adapter="",
                           modes={READ_ONLY: mode, WRITE_CAPABLE: mode},
                           **({"writers": writers, "writers_stated": True} if writers
                              else {}))
            for lane in engine.LANES}


def _dispatch_setup(args: argparse.Namespace) -> tuple[dict[str, LaneSpec], Path]:
    """The lanes and the supervisor a dispatching command runs with, each checked before
    the lock is taken or anything is planned."""
    untrusted = bool(getattr(args, "untrusted", False))
    lanes = apply_capacity_overrides(load_adapter_config(args.adapter, untrusted=untrusted),
                                     getattr(args, "slots", None),
                                     getattr(args, "writers", None))
    # Resolved before it is checked, because it is checked HERE and run THERE: every
    # supervisor is launched with the run directory as its working directory, so a relative
    # spelling that exists beside the caller names nothing beside the run. The attempts then
    # produce no status at all and drift to `uncertain` while holding their lanes.
    supervisor = _canonical(Path(args.supervisor) if args.supervisor
                            else default_supervisor(), "supervisor")
    # A refusal here is not an absence, and the difference is what the operator is told:
    # "install it beside this skill" sends somebody to reinstall a file that is already
    # there and that this account cannot read.
    info = _stat_or_absent(supervisor)
    if info is None:
        raise DriverError(
            f"the supervisor is not at {supervisor}; install it beside this skill -- it is the "
            f"diff-review skill's review_runner.py, and this one needs both -- or pass "
            f"--supervisor")
    if not stat.S_ISREG(info.st_mode):
        raise DriverError(
            f"{supervisor} is not a file, so it is not the supervisor this run launches "
            f"every attempt with; pass --supervisor")
    # Before the lock and the plan: a backend written for the wrong harness, or a key that
    # is not exported, found at the first launch has already cost a reading round.
    lanes = resolve_lane_backends(lanes, supervisor)
    preflight_lanes(lanes)
    if untrusted:
        placed = macos_denied_problem(Path(args.rundir).absolute()) \
            if getattr(args, "rundir", None) else None
        lanes = confine_or_fall_back(
            lanes, lambda lane: placed or confinement_problem(lane, supervisor=supervisor))
        refuse_an_unaccepted_fallback(lanes, args.accept_one_model)
        refuse_untrusted_commands_the_supervisor_would(lanes, supervisor)
    if args.max_capture_bytes <= 0:
        raise DriverError("--max-capture-bytes must be a positive number of bytes; a cap "
                          "of zero bounds every reply to nothing")
    if args.probe_backoff < 0:
        raise DriverError("--probe-backoff cannot be negative")
    for flag, value in (("--keep-repro-bytes", args.keep_repro_bytes),
                        ("--disk-floor-bytes", args.disk_floor_bytes),
                        ("--build-margin-bytes", args.build_margin_bytes)):
        if value < 0:
            raise DriverError(f"{flag} cannot be negative")
    return lanes, supervisor


def _command_run(args: argparse.Namespace, rundir: Path, lock: RunLock) -> int:
    lanes, supervisor = _dispatch_setup(args)
    job = Path(args.job).absolute() if args.job else None
    # **The lock first, before anything is inspected.** Taking it after planning leaves
    # bootstrap unowned, and two drivers could then both see one `.partial` directory with
    # one of them deleting the other's live planning.
    given = Path(args.rundir).absolute()
    with lock:
        # **The first thing done under ownership, before any lengthy work.** A stale request
        # belongs to a run that is over; every request after this line belongs to this one.
        # Cleared any later, planning and its snapshot copy sit inside the window, and an
        # operator asking this driver to stop has the request they just made deleted and the
        # work dispatched anyway.
        clear_drain_request(rundir, given)
        # And said out loud, before it matters, because the path is not always the one an
        # operator would guess: `--rundir` may be an alias and ownership is canonical.
        if args.go:
            sys.stdout.write(f"To stop this run: create {drain_flags(rundir)[0]}\n")
            # Flushed, and this is the whole reason the line exists. stdout is
            # block-buffered whenever it is a pipe or a file, which is how a run of hours
            # is actually started; planning then runs under `redirect_stdout`, which swaps
            # the stream without flushing the real one, so the first thing to reach the
            # operator would be the round line AFTER planning. The window this names is the
            # one during planning. A path delivered after it is a path delivered too late.
            sys.stdout.flush()
        limits = limits_document(lanes)
        bootstrap(rundir, job, limits=limits, untrusted=args.untrusted)
        refuse_an_old_run_before_reported(rundir)
        refuse_a_changed_trust(rundir, args.untrusted)
        say_fallbacks(rundir, lanes)
        # Pinned at plan time and refused on a resume with a different one: a run whose
        # lanes changed part-way cannot be described truthfully by one record.
        _pin_adapter(rundir, lanes)
        if sync_limits(rundir, limits):
            _progress(rundir, f"rewrote {engine.LIMITS_FILE_NAME}: the adapter's limits "
                              f"changed, and only units planned from here on use them")
        if not args.go:
            sys.stdout.write(_preview(rundir, lanes))
            return EXIT_OK
        # A run started with `--go` shows no preview, and these are the lines of it about
        # what leaves the machine and what the run can do, rather than how long it takes.
        sys.stdout.write(_copied_outside_scope(rundir))
        sys.stdout.write(_no_test_warning(rundir))
        sys.stdout.flush()
        return _drive(_run_from(args, rundir, lanes, supervisor, given), args)


def _run_from(args: argparse.Namespace, rundir: Path, lanes: dict[str, LaneSpec],
              supervisor: Path, given: Path, budget_name: str = BUDGET_NAME) -> Run:
    return Run(rundir, lanes, supervisor, grace=args.grace,
               poll=args.poll, max_hours=args.max_hours, given=given,
               probe_backoff=args.probe_backoff,
               max_capture_bytes=args.max_capture_bytes,
               keep_repro_bytes=args.keep_repro_bytes,
               disk_floor=args.disk_floor_bytes,
               build_margin=args.build_margin_bytes,
               budget_name=budget_name)


def _drive(run: Run, args: argparse.Namespace, generation: int | None = None) -> int:
    """Run the loop with the operator's grant applied and the drain armed, and put the
    caller's signal handling back afterwards."""
    # `is not None`, not truth: `--extend 0` is how an operator takes an earlier grant
    # back, and a test of truth would read it as "not given". A negative number is
    # refused rather than clamped, because clamped to zero it would revoke a grant nobody
    # meant to revoke.
    if args.extend is not None and args.extend < 0:
        raise DriverError("--extend must be zero or more hours; zero takes an earlier "
                          "grant back")
    if args.extend is not None:
        run.extend(args.extend)
    previous = _arm_drain(run)
    try:
        return run.loop(generation)
    finally:
        run.save_budget(force=True)
        # Put the handlers back. Called in-process — which is how the suite calls it —
        # this would otherwise leave the caller's own interrupt handling replaced by
        # one that writes into a run that has finished.
        for signum, handler in previous:
            with contextlib.suppress(ValueError, OSError, TypeError):
                signal.signal(signum, handler)


def _command_resynthesize(args: argparse.Namespace, rundir: Path, lock: RunLock) -> int:
    """Write a reported run's synthesis again as a later generation, and publish it over
    the report the run has; or carry on the generation an earlier call left unpublished.

    **Its own loop, not the run's**, which stops at `reported`: the marker stays there for
    every later generation, so a plain `run` on the directory still finds it finished. The
    generation has its own budget and its own adapter pin, so a recovery on another
    adapter, or long after the run spent its hours, is not refused for what the run did."""
    lanes, supervisor = _dispatch_setup(args)
    given = Path(args.rundir).absolute()
    with lock:
        # As a run does, and for the same reason: a request left from before this driver
        # owned the run belongs to a run that is over.
        clear_drain_request(rundir, given)
        sys.stdout.write(f"To stop this run: create {drain_flags(rundir)[0]}\n")
        sys.stdout.flush()
        refuse_a_changed_trust(rundir, args.untrusted)
        say_fallbacks(rundir, lanes)
        marker = _marker(rundir)
        if marker != REPORTED_STAGE:
            raise DriverError(
                f"{rundir} is at stage {marker!r}; resynthesize writes the synthesis of a "
                f"run that is already {REPORTED_STAGE!r} again, so carry this one to its "
                f"report with `run` first")
        generation = (engine.publishing_generation(rundir)
                      or engine.building_generation(rundir, _units(rundir)))
        # Asked before anything is written: a run with nothing to write up is left exactly
        # as it is, its limits, its log and its listing included.
        if generation is None:
            try:
                needed = engine.defects_needing_a_write_up(rundir)
            except engine.ReviewPanelError as exc:
                raise DriverError(f"synthesize --new-generation refused this run:\n{exc}") \
                    from exc
            if not needed:
                sys.stdout.write(engine.NOTHING_TO_RESYNTHESIZE + "\n")
                return EXIT_OK
        # A generation being resumed is checked against its pin before anything is
        # rewritten: one generation's write-ups cannot be described by two adapters.
        if generation is not None:
            _pin_adapter(rundir, lanes, generation_pin_name(generation),
                         f"synthesis generation {generation}")
        # Before planning, so lowered limits reach a run planned before they were set; every
        # unit records the limits it was planned under, so units already planned keep theirs.
        if sync_limits(rundir, limits_document(lanes)):
            _progress(rundir, f"rewrote {engine.LIMITS_FILE_NAME}: the adapter's limits "
                              f"changed, and only units planned from here on use them")
        if generation is None:
            for name in clear_engine_claims(rundir):
                sys.stdout.write(f"cleared {name}, which a killed {name.split('.')[0]} left "
                                 f"behind\n")
            before = frozenset(unit["id"] for unit in _units(rundir)
                               if isinstance(unit.get("id"), str))
            code, out, err = _engine_stage("synthesize", str(rundir), "--new-generation")
            if out.strip():
                sys.stdout.write(out.rstrip() + "\n")
            if code != 0:
                raise DriverError(f"synthesize --new-generation refused this run:\n"
                                  f"{err or out}")
            generation = engine.building_generation(rundir, _units(rundir))
            if generation is None:
                raise DriverError("synthesize --new-generation returned success without "
                                  "planning a generation")
            line = planned_line("synthesize --new-generation", before, _units(rundir))
            sys.stdout.write(line + "\n")
            _progress(rundir, line)
            _pin_adapter(rundir, lanes, generation_pin_name(generation),
                         f"synthesis generation {generation}")
            _progress(rundir, f"planned synthesis generation {generation}")
        sys.stdout.flush()
        return _drive(_run_from(args, rundir, lanes, supervisor, given,
                                generation_budget_name(generation)), args, generation)


def fallback_line(lane: str, spec: LaneSpec) -> str:
    return (f"lane {lane}: the confined Codex cannot be enforced here ({spec.fallback}); "
            f"the lane runs the Claude lane's read-only command instead, so both lanes "
            f"are Claude and the review has one model, not two")


def refuse_an_unaccepted_fallback(lanes: dict[str, LaneSpec], accepted: bool) -> None:
    """Stop, before anything is planned, a run that lost its second model, unless the
    operator said one model will do. A line of output is easy to miss, and a run planned
    with the fallback cannot take the second model back."""
    lost = [(lane, spec) for lane, spec in sorted(lanes.items()) if spec.fallback]
    if lost and not accepted:
        why = "\n".join(f"  lane {lane}: {spec.fallback}" for lane, spec in lost)
        raise DriverError(
            f"this run would lose its second model: the confined Codex cannot be enforced "
            f"here, so both lanes would run Claude.\n{why}\n"
            f"Fix that and run this again, or pass {ACCEPT_ONE_MODEL} to review with Claude "
            f"alone. Nothing was started")


def say_fallbacks(rundir: Path, lanes: dict[str, LaneSpec]) -> None:
    """Say, on stdout and in the progress log, which lane runs Claude in place of a confined
    Codex, and why. ``dispatch.json`` records the same, and the report renders it."""
    for lane, spec in sorted(lanes.items()):
        if not spec.fallback:
            continue
        line = fallback_line(lane, spec)
        sys.stdout.write(line + "\n")
        _progress(rundir, line)
    sys.stdout.flush()


def refuse_a_changed_trust(rundir: Path, untrusted: bool) -> None:
    """Refuse a command whose ``--untrusted`` differs from what the run was planned with.

    The engine's record, written at plan time and never rewritten, is the answer every stage
    reads, so it is the one this is compared with. The same rule as a runtime, a model or a
    backend: one run is described by one configuration. Dropped on a resume, the units still
    to come would run commands this run was planned never to run."""
    try:
        planned = engine.read_untrusted(rundir)
    except engine.ReviewPanelError as exc:
        raise DriverError(str(exc)) from exc
    if planned and not untrusted:
        raise DriverError(
            f"{rundir} was planned in untrusted mode, which runs no code from the reviewed "
            f"tree; pass --untrusted to carry it on. A run cannot drop it half way through")
    if untrusted and not planned:
        raise DriverError(
            f"{rundir} was planned without --untrusted, and units of it may already have "
            f"run code from the reviewed tree; plan a new run with --untrusted instead")


def _pin_adapter(rundir: Path, lanes: dict[str, LaneSpec], name: str = "adapter-pin.json",
                what: str = "a run") -> None:
    """Record the configuration this run is planned against, and refuse a resume with a
    different one. A run whose lanes changed half way through has no honest provenance:
    the report would name one adapter for work two of them did.

    **Who played, not how they ran**: the same model reached through another backend or
    another credential is a different player, so the backend and the settings are pinned;
    `slots` is not. A launching-side name and a literal value are pinned as digests — the
    one may be a key pasted where a name belongs — and a lane with neither field pins exactly
    what it always did, so a run planned before lanes carried them still resumes.
    """
    fingerprint = {}
    for lane, spec in lanes.items():
        pinned = {"runtime": spec.runtime, "model": spec.model,
                  "account": spec.account, "adapter": spec.adapter}
        if spec.backend is not None:
            pinned["backend"] = spec.backend
        if spec.resolved is not None:
            pinned["backend_digest"] = spec.resolved.digest
        if spec.env:
            pinned["env"] = {name: _name_digest(value) for name, value in spec.env}
        if spec.env_from_parent:
            pinned["env_from_parent"] = {child: _name_digest(parent)
                                         for child, parent in spec.env_from_parent}
        # A lane standing in for a confined Codex is pinned as such, so a resume where the
        # confinement holds again is refused rather than mixing two players in one lane.
        if spec.fallback:
            pinned["in_place_of_confined_codex"] = True
        fingerprint[lane] = pinned
    # Only where it holds, so a trusted run's pin has no `untrusted` field and still matches
    # a pin written without one when the run resumes.
    if any(spec.untrusted for spec in lanes.values()):
        fingerprint["untrusted"] = True
    path = rundir / name
    existing = _read_json(path)
    if existing is None:
        _write_json(path, fingerprint)
        return
    # A pin written before backends were digested is compared on what it pinned, so a run
    # started then still resumes on the same backend.
    compared = {lane: ({key: value for key, value in pinned.items() if key != "backend_digest"}
                       if isinstance(existing, dict) and isinstance(existing.get(lane), dict)
                       and "backend_digest" not in existing[lane] else pinned)
                for lane, pinned in fingerprint.items()}
    if existing != compared:
        raise DriverError(
            f"{path} pins a different adapter configuration than the one given; {what} "
            f"cannot change the lanes it is described by half way through")


def _name_digest(text: str) -> str:
    """Enough of a SHA-256 of ``text`` to tell two apart, and not enough to be either."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _inventory_paths(rundir: Path, key: str) -> list[str]:
    """The paths one list of ``inventory.json`` records — entries that are file records or
    bare paths — or none where it records none."""
    inventory = _read_json(rundir / INVENTORY_NAME)
    entries = inventory.get(key) if isinstance(inventory, dict) else None
    paths = [entry.get("path") if isinstance(entry, dict) else entry
             for entry in (entries if isinstance(entries, list) else [])]
    return [path for path in paths if isinstance(path, str)]


def _copied_outside_scope(rundir: Path) -> str:
    """The lines saying how many lockfiles and support files outside the review the snapshot
    carries, or nothing where it carries none."""
    line = engine.copied_outside_scope_line(_inventory_paths(rundir, "context"),
                                            _inventory_paths(rundir, "support"))
    return line + "\n" if line else ""


def _no_test_warning(rundir: Path) -> str:
    """The engine's warning for a run asking for test patches over a snapshot holding no
    test, off the job and the inventory the run directory keeps, or nothing."""
    job = _read_json(rundir / engine.JOB_FILE_NAME)
    line = engine.no_test_warning(
        engine.test_patch_threshold(job) if isinstance(job, dict) else None,
        _inventory_paths(rundir, "files") + _inventory_paths(rundir, "context"))
    return line + "\n" if line else ""


def _preview(rundir: Path, lanes: dict[str, LaneSpec]) -> str:
    """What ``--go`` would start, and **how it would be spread**. A unit count alone cannot
    say how long a run will take, so the shape of the run is printed per lane: how many
    units, how many at once, and which ones queue behind each other run-wide."""
    listed = _units(rundir)
    # A unit over its lane's hard ceiling is never sent, so it is no wave's work.
    dispatchable = [unit for unit in listed if not _never_dispatched(unit)]
    held = len(listed) - len(dispatchable)
    # Nor is a unit that has landed, on a resumed run: it is finished, as `Run.terminal`
    # counts it.
    units = [unit for unit in dispatchable
             if not (isinstance(unit.get("id"), str) and landed(rundir, unit["id"]))]
    done = len(dispatchable) - len(units)
    stage = _marker(rundir)
    lines = [f"{engine.RUNDIR_LINE}{rundir}", "",
             f"stage: {stage}",
             # The only round whose size is known before reading: every later stage plans
             # from what this one finds, and says what it planned when it plans it. A run
             # resumed past reading lists the rounds it has not finished as well.
             (f"reading round: {len(units)} unit(s) to dispatch"
              if stage == engine.READING_STAGE else f"units listed: {len(units)}")
             + (f"; {done} already landed" if done else "")
             + (f"; {held} more over its lane's hard ceiling, listed and never dispatched"
                if held else "")]
    copied = _copied_outside_scope(rundir) + _no_test_warning(rundir)
    if copied:
        lines.append(copied.rstrip("\n"))
    for lane, spec in lanes.items():
        missing = markers_missing_from_write_capable(spec.modes[READ_ONLY].command,
                                                     spec.modes[WRITE_CAPABLE].command)
        if missing:
            shown = ", ".join(f"{PLACEHOLDER_OPEN}{m}{PLACEHOLDER_CLOSE}" for m in missing)
            lines.append(f"warning: lane {lane}'s write-capable command lacks {shown}, which "
                         f"its read-only command uses; a runtime that reads only the "
                         f"directories it is given will not reach what it names")
    for kind, total, _held in sorted(kind_counts(units)):
        lines.append(f"  {kind}: {total}")
    lines.append("")
    writers, writers_stated = run_writers(lanes)
    reads_only = (any(spec.untrusted for spec in lanes.values())
                  or engine.read_execution_off(rundir))
    for lane, spec in lanes.items():
        mine = [u for u in units if u.get("lane", engine.LANES[0]) == lane]
        shared = 0 if reads_only else sum(1 for u in mine
                                          if u.get("kind") in WRITE_CAPABLE_KINDS)
        free = len(mine) - shared
        lines.append(f"lane {lane}: {spec.slots} slot(s)"
                     f"{'' if spec.slots_stated else ' (the default; set slots or pass --slots to change it)'}; "
                     f"{free} unit(s) run up to "
                     f"{spec.slots} at a time, in about {-(-free // spec.slots)} "
                     f"wave(s)" + (f"; {shared} write-capable unit(s) share the run-wide "
                                   f"writers limit" if shared else ""))
        # Which lanes pause together: an outage pauses every lane on its account.
        together = [other for other, theirs in lanes.items()
                    if other != lane and theirs.account == spec.account]
        lines.append(f"  account {spec.account!r}"
                     + (f", shared with lane {', '.join(together)}: an outage pauses both"
                        if together else ""))
    kinds = ", ".join(sorted(WRITE_CAPABLE_KINDS))
    if any(spec.untrusted for spec in lanes.values()):
        lines.append(f"Untrusted mode: {engine.UNTRUSTED_REASON}. Every unit runs its lane's "
                     f"read-only command, which the supervisor refuses unless it is a Claude "
                     f"session that can only read and search or a Codex session confined to "
                     f"reading its working directory; no capability probe is planned and no "
                     f"reproduction is run.")
    elif reads_only:
        lines.append(f"Execution is off for this job: every unit runs its lane's read-only "
                     f"command, none counts against writers, no capability probe is planned "
                     f"and no reproduction is run. Every verdict is a reading.")
    elif writers > 1:
        lines.append(f"Write-capable units ({kinds}) run up to {writers} at a time across "
                     f"both lanes (writers: {writers}, as the adapter or --writers sets it), each lane "
                     f"within its slots. They build and run the tree, and separate copies "
                     f"still share ports, caches and credentials, so this is the operator's "
                     f"claim that those do not collide; the report prints it.")
    else:
        stated = "" if writers_stated else ", the default; set writers or pass --writers to change it"
        lines.append(f"Write-capable units ({kinds}) run one at a time across both lanes "
                     f"(writers: 1{stated}), whatever the slots say: they build and run the "
                     f"tree, and separate copies still share ports, caches and credentials.")
    lines.append("")
    # Again here, since the first saying scrolls away behind the rest of the preview.
    lines += [f"WARNING: {fallback_line(lane, spec)}"
              for lane, spec in sorted(lanes.items()) if spec.fallback]
    lines.append("Nothing was dispatched: pass --go to run it.")
    return "\n".join(lines) + "\n"


def _arm_drain(run: Run) -> list[tuple[int, object]]:
    """``SIGTERM`` stops all claiming run-wide, lets running attempts finish, and exits
    resumable. Drain is run-wide rather than per round, and it never rolls into the next
    round: a signal asking a run to stop must not be answered by starting more work.

    **This is the POSIX half of the drain, and it is only half.** A handler installed where
    signals are not delivered is a handler that never runs, so the request that works on
    every platform is the file :data:`DRAIN_SUFFIX` names — see `Run.stop_requested`. Both
    reach the same flag and mean the same thing.

    Returns what was installed before, so an in-process caller gets its own handling back.
    """
    def _drain(_signum, _frame):
        run.draining = True
        run.say("draining: no new attempts will be claimed")
    previous: list[tuple[int, object]] = []
    for name in ("SIGTERM", "SIGINT"):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                previous.append((signum, signal.signal(signum, _drain)))
            except (ValueError, OSError):
                pass
    return previous


if __name__ == "__main__":
    sys.exit(main())
