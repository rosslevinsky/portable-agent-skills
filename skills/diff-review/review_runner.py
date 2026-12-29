#!/usr/bin/env python3
"""review_runner.py — supervise ONE adversarial (cross-model) code review.

Launches a reviewer CLI as a child process and supervises it for exactly as long as the
review runs, then reports and exits. It:

  * tees the child's raw stream to an optional **display log** (append-only, best-effort)
    and updates a liveness heartbeat on **every chunk** received,
  * routes the authoritative **verdict** to a *separate* findings file,
  * enforces an **idle/heartbeat timeout**, an absolute **wall-clock deadline** and child
    **exit**,
  * owns the child's PID/process-group, so the kill and the exit status are real.

Liveness is judged from the child's live stream the supervisor reads in-process — never by
re-reading the display log, which stays a pure, read-by-nothing artifact.

**It writes only files it creates, and removes only those.** ``--findings`` and
``--verdict-json`` must not already exist; the run refuses to start otherwise. So a gate
can never read a previous run's verdict as this one's. ``--display`` is the documented
exception: append-only, shared and never removed.

The output chain is unbuffered end to end: the reviewer runs per-event-flushed, and the
supervisor reads raw chunks (``os.read``) so the heartbeat ticks per chunk rather than per
newline. A silent window is therefore a genuine stall, not buffering.

Stdlib only. The reviewer command is passed as argv DATA after ``--``; no branded CLI name
is baked in here, and ``cmd[0]`` is resolved with ``shutil.which`` so Windows ``.cmd``
shims work. Every SUPERVISED run prints exactly one JSON ``{"status": ...}`` line to stdout
— including when the supervisor is itself signaled — while ``--help`` is an ordinary
argparse path. The status is ``ok`` | ``idle_timeout`` | ``deadline`` | ``error``, with a
``reason`` on every non-``ok``, and exit 0 only on a clean review.

**Two flags are opt-in, and that is the whole of their contract.** ``--status-detail`` adds
``terminal_detail``, ``terminal_detail_source`` and ``usage`` to the status line, and
``--max-capture-bytes`` bounds what is retained;
a caller that passes neither sees exactly the bytes it has always seen, key for key. They
are opt-in rather than always-on because adding a field to the status line is a change
every existing caller would have to absorb, and the reasons for wanting them — telling a
provider outage apart from a bad answer, totalling what a run used — belong to one caller.

**A backend chooses the agent's model.** ``--backend NAME`` reads a named entry from the
user's backends file — which model, the harness it is written for, provider arguments and
settings, and the names of the variables holding a key — checks it fits the program being
launched, fills the ``⟪model⟫`` and ``⟪backend_args⟫`` markers, and gives the agent a copy of
this process's environment with those settings merged on top. No forwarded value is written
anywhere. With no backend and no environment flag the agent inherits the environment as is.

Known limitation — native Windows batch shims: if ``shutil.which`` resolves the reviewer to
a ``.cmd``/``.bat``, Windows runs it through the shell, which reinterprets ``%VAR%`` / ``&``
outside Python's quoting. Prefer a non-shim executable, or run under WSL/Git-Bash.
"""
import argparse
import codecs
import contextlib
import hashlib
import io
import itertools
import json
import math
import ntpath
import os
import platform as host_platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


def _emit(status, **extra):
    """Print the one-line JSON status contract; return the process exit code."""
    payload = {"status": status}
    payload.update(extra)
    # FLUSHED, because stdout is block-buffered whenever it is a pipe — which is how every
    # caller runs this — and any path that ends in `os._exit` skips the buffer entirely,
    # losing the one line this program contracts to print.
    print(json.dumps(payload), flush=True)
    return 0 if status == "ok" else 1


# --- structured-output schema plumbing ---------------------------------------
# ONE schema file (``review-schema.json``, shipped beside this script) feeds both runtimes,
# which disagree on how a schema is passed: one flag takes a FILE PATH, the other takes it
# INLINE. Rather than duplicating the document per runtime — or making the caller shell out
# to `cat`, which no native-Windows caller can do — the adapter writes a placeholder in the
# reviewer argv and this substitutes it.
PLACEHOLDER_OPEN = "⟪"
PLACEHOLDER_CLOSE = "⟫"
SCHEMA_PATH_MARKER = f"{PLACEHOLDER_OPEN}schema_path{PLACEHOLDER_CLOSE}"
SCHEMA_JSON_MARKER = f"{PLACEHOLDER_OPEN}schema_json{PLACEHOLDER_CLOSE}"

# A decoded object is only accepted as the verdict when it carries EVERY required
# top-level field, in a usable shape (see ``_is_verdict``). Strictness is safe here because
# a missing verdict degrades — the narrative transcript is still the primary product —
# whereas adopting unrelated JSON out of a transcript would be silently wrong.
VERDICT_KEYS = ("findings", "overall", "blocking_count")


def _substitute_schema(cmd, schema):
    """Replace the schema placeholders in ``cmd``; return (argv, error_reason).

    The document is decoded and re-serialized compactly rather than passed through verbatim,
    so a malformed schema is caught HERE instead of inside a spawned CLI's flag parser. A
    marker with no ``--schema`` (or an unreadable one) is a hard error: the caller asked for
    enforcement, so silently launching an unenforced review would misreport what ran.
    """
    markers_used = any(
        SCHEMA_PATH_MARKER in part or SCHEMA_JSON_MARKER in part for part in cmd
    )
    if not markers_used:
        return cmd, None
    if not schema:
        return None, (
            f"reviewer argv uses {SCHEMA_PATH_MARKER}/{SCHEMA_JSON_MARKER} but no "
            f"--schema was given"
        )
    try:
        document = json.loads(Path(schema).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"--schema is missing, unreadable, or not valid JSON: {exc}"
    path_form = str(Path(schema).resolve())
    json_form = json.dumps(document, separators=(",", ":"))
    return [
        part.replace(SCHEMA_PATH_MARKER, path_form).replace(
            SCHEMA_JSON_MARKER, json_form
        )
        for part in cmd
    ], None


# --- backends: which model, where, and with what credentials ------------------------------
# A backend is a named entry in ONE user-level JSON file. It never says how an agent is
# launched — the caller's command does that — only which model, the harness it is written
# for, the arguments and settings that point that harness at a provider, and which variables
# of this process carry the credential. This program is the only reader of the file: other
# engines ask it through `--resolve-backend` rather than parsing the file a second way.
#
# A backend with no credential field at all is ordinary: it is the shape of the harness's own
# sign-in and of a gateway whose helper the harness runs itself. Nothing here can tell those
# apart from a backend that points a signed-in harness at a third party with no credential,
# because that would mean knowing providers — so nothing here calls any backend safe.
BACKENDS_ENV_VAR = "PORTABLE_AGENT_SKILLS_BACKENDS"
MODEL_MARKER = f"{PLACEHOLDER_OPEN}model{PLACEHOLDER_CLOSE}"
BACKEND_ARGS_MARKER = f"{PLACEHOLDER_OPEN}backend_args{PLACEHOLDER_CLOSE}"
BACKEND_FIELDS = ("harness", "model", "args", "env", "env_from_parent")
COMMENT_PREFIX = "//"
# The suffixes a platform launcher adds to a program's name: `some-cli.cmd` is `some-cli`.
_LAUNCHER_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


def backends_path():
    """The user's backends file: the override variable when set, else under the home folder.

    The same on every platform, beside the folders both harnesses keep their own settings in,
    and built from `Path.home()` because nothing expands a literal `~` in a path handed to
    Python.
    """
    override = os.environ.get(BACKENDS_ENV_VAR)
    if override:
        return Path(override)
    return Path.home() / ".portable-agent-skills" / "backends.json"


def harness_of(program):
    """The harness a program name launches: its last path part, without a launcher suffix.

    Case-folded, because Windows answers `Codex.EXE` for the program a POSIX box calls `codex`.
    Both separators are split on, so a Windows path read anywhere names the same program.
    """
    base = program.replace("\\", "/").rsplit("/", 1)[-1]
    stem, suffix = os.path.splitext(base)
    if suffix.lower() in _LAUNCHER_SUFFIXES:
        base = stem
    return base.casefold()


def _env_key(name):
    """The key a variable is stored under. Windows names are case-insensitive, and
    `os.environ` there holds them upper-cased, so `Path` and `PATH` must not become two."""
    return name.upper() if os.name == "nt" else name


# A variable name, and nothing else. Stricter than any platform requires, because the one
# realistic thing typed where a name belongs is a key, and a key has a hyphen or a prefix
# this refuses. A refused name is never quoted back: it may be that key.
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_NOT_A_NAME = ("is not a variable name (letters, digits and underscores, not starting with a "
               "digit); it is not quoted here, in case a value was typed in its place")


def _bad_env_name(name):
    return not _ENV_NAME.match(name)


def _unique_keys(pairs):
    """`json.loads` keeps the LAST of two equal keys in silence; a backends file that names one
    backend twice would run whichever came second. Refused instead."""
    found = {}
    for key, value in pairs:
        if key in found:
            # Unquoted: inside `env` the key may be something typed where a name belongs.
            raise ValueError("a key is defined more than once in one object")
        found[key] = value
    return found


def _validated_backend(name, entry, where):
    """Check one backend strictly and return it with every field present.

    Strings throughout and unknown keys refused, so a mistake fails here, naming the backend
    and the field, rather than as a `TypeError` inside a spawn. Messages name fields and
    variables and never quote a value.
    """
    def refuse(problem):
        raise _Refused(f"backend {name!r} in {where}: {problem}")

    if not name:
        raise _Refused(f"{where}: a backend's name must not be empty")
    if not isinstance(entry, dict):
        refuse("must be a JSON object of " + ", ".join(BACKEND_FIELDS))
    unknown = sorted(set(entry) - set(BACKEND_FIELDS))
    if unknown:
        refuse(f"unknown key(s) {', '.join(unknown)}; a backend has only "
               f"{', '.join(BACKEND_FIELDS)}")
    for field in ("harness", "model"):
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            refuse(f"'{field}' is required and must be a non-empty string")
    args = entry.get("args", [])
    if not isinstance(args, list) or not all(isinstance(part, str) for part in args):
        refuse("'args' must be a list of strings")
    mappings = {}
    for field in ("env", "env_from_parent"):
        mapping = entry.get(field, {})
        if not isinstance(mapping, dict):
            refuse(f"'{field}' must be an object of variable name to string")
        for child, value in mapping.items():
            if _bad_env_name(child):
                refuse(f"an entry in '{field}' {_NOT_A_NAME}")
            if not isinstance(value, str):
                refuse(f"'{field}' entry {child!r} must be a string")
            if field == "env_from_parent" and _bad_env_name(value):
                refuse(f"'{field}' entry {child!r}: the variable it reads {_NOT_A_NAME}")
            if "\0" in value:
                refuse(f"'{field}' entry {child!r} holds a NUL character")
        mappings[field] = dict(mapping)
    both = ({_env_key(n) for n in mappings["env"]}
            & {_env_key(n) for n in mappings["env_from_parent"]})
    if both:
        refuse(f"{', '.join(sorted(both))} is set by both 'env' and 'env_from_parent'")
    return {"harness": entry["harness"], "model": entry["model"], "args": list(args),
            "env": mappings["env"], "env_from_parent": mappings["env_from_parent"]}


def resolve_backend(name):
    """Read the backends file and return the named backend, every field present.

    The whole file is validated, not only the entry asked for, so a mistake in it is reported
    the first time the file is read rather than the first time that entry is used.
    """
    path = backends_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _Refused(
            f"backend {name!r} was asked for, but there is no backends file at {path}. "
            f"Create it, or set {BACKENDS_ENV_VAR} to the file you keep") from None
    except (OSError, ValueError) as exc:
        raise _Refused(f"the backends file {path} could not be read as UTF-8 text: "
                       f"{type(exc).__name__}") from None
    try:
        document = json.loads(text, object_pairs_hook=_unique_keys)
    except ValueError as exc:
        raise _Refused(f"the backends file {path} is not valid JSON: {exc}") from None
    if not isinstance(document, dict):
        raise _Refused(f"the backends file {path} must be a JSON object mapping each "
                       f"backend's name to its fields")
    # JSON has no comments: a name starting `//` sets an entry aside, whatever it holds.
    backends = {key: _validated_backend(key, entry, path) for key, entry in document.items()
                if not key.startswith(COMMENT_PREFIX)}
    if name not in backends:
        defined = ", ".join(sorted(backends)) or "none"
        raise _Refused(f"no backend named {name!r} in {path}; defined: {defined}")
    return backends[name]


def _contains_run(cmd, run):
    return any(cmd[i:i + len(run)] == run for i in range(len(cmd) - len(run) + 1))


def _setting_value(part):
    """The value of a `key=value`, `key="value"` or `key='value'` argument, or None otherwise.

    A key holds no whitespace, so a sentence in a prompt that happens to contain `=` is not
    read as a setting.
    """
    key, sep, value = part.partition("=")
    if not sep or not key or any(ch.isspace() for ch in key):
        return None
    # Both TOML string forms: Codex's `-c` accepts a literal string ('…') as well.
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _fills_model(part):
    """Where the model marker is filled: the whole argument, or a setting's whole value.

    Nowhere else, because a review prompt is an argument too and may mention the marker; the
    reviewed text must reach the agent exactly as it was written.
    """
    return part == MODEL_MARKER or _setting_value(part) == MODEL_MARKER


def _with_model(part, model):
    if part == MODEL_MARKER:
        return model
    key, sep, value = part.partition("=")
    return key + sep + value.replace(MODEL_MARKER, model)


def backend_digest(backend):
    """A short digest of a backend's fields, exactly as `--resolve-backend` prints them.

    The engines take the same digest of the printed fields when a run begins and hand it back
    with `--backend-digest` on every launch, so the formula here and theirs must stay the same:
    sorted-key JSON, SHA-256, the first sixteen hex characters.
    """
    text = json.dumps(backend, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _apply_backend(cmd, backend, name):
    """Fit a backend to the agent argv: check its harness, fill the two markers.

    Whoever builds a command may fill the markers itself and pass `--backend` only for the
    environment and the harness check; an argv with no markers left passes through unchanged.
    `⟪backend_args⟫` is filled only where an argument is exactly the marker, and `⟪model⟫` only
    where `_fills_model` says; any other mention of either is text and is left alone.
    """
    marked = any(_fills_model(part) or part == BACKEND_ARGS_MARKER for part in cmd)
    if backend is None:
        if marked:
            raise _Refused(f"the agent argv uses {MODEL_MARKER} or {BACKEND_ARGS_MARKER} but "
                           f"no --backend was given, so there is nothing to fill them with")
        return cmd
    # A backend's settings reach only the CLI it was written for. On another one they are
    # ignored, and the agent silently runs that CLI's default provider while the run credits
    # this backend's model.
    launched, expected = harness_of(cmd[0]), harness_of(backend["harness"])
    if launched != expected:
        raise _Refused(f"backend {name!r} is written for harness {expected!r}, but the agent "
                       f"argv launches {launched!r}. Use a backend written for {launched!r}")
    model = backend["model"]
    # The model marker is filled inside the backend's own args too, where a harness takes
    # the model as one of its provider settings.
    args = [_with_model(part, model) if _fills_model(part) else part
            for part in backend["args"]]
    # Args with nowhere to go would be dropped, and the agent would reach the harness's
    # default provider. Present already as a run of the argv means the caller filled them.
    if args and BACKEND_ARGS_MARKER not in cmd and not _contains_run(cmd, args):
        raise _Refused(f"backend {name!r} has 'args', but the agent argv has no "
                       f"{BACKEND_ARGS_MARKER} to put them in and does not already carry "
                       f"them, so its provider settings would be dropped")
    filled = []
    for part in cmd:
        if part == BACKEND_ARGS_MARKER:
            filled.extend(args)
        else:
            filled.append(_with_model(part, model) if _fills_model(part) else part)
    # A model that reaches no argument never ran, while the run credits it — the same silent
    # mismatch as dropped args. It must stand as an argument or as a setting's value.
    if not any(part == model or _setting_value(part) == model for part in filled):
        raise _Refused(f"backend {name!r} names model {model!r}, but no argument of the agent "
                       f"argv carries it: add {MODEL_MARKER} where the CLI takes its model")
    return filled


def _flag_pairs(values, flag, value_is_name):
    pairs = []
    for position, raw in enumerate(values or (), 1):
        name, sep, value = raw.partition("=")
        # Positions, never the text: a malformed pair may be a value typed in the wrong place.
        if not sep or _bad_env_name(name) or (value_is_name and _bad_env_name(value)):
            shape = "CHILD=PARENT" if value_is_name else "NAME=VALUE"
            raise _Refused(f"{flag} number {position} is not {shape}")
        if "\0" in value:
            raise _Refused(f"{flag} number {position} holds a NUL character")
        pairs.append((name, value))
    return pairs


def _launch_settings(args):
    """Resolve `--backend` and build the agent's environment; return (backend, env).

    `env` is None when there is nothing to set, so the child inherits this process's
    environment exactly as it always has. Otherwise it is a COPY of that environment with the
    settings merged on top: `Popen(env=...)` replaces rather than extends, and a replaced
    environment loses PATH, and on Windows PATHEXT and SYSTEMROOT, so the CLI cannot start.

    A forwarded value is read here and placed in the child's environment and nowhere else —
    no message below quotes one.
    """
    name = getattr(args, "backend", None)
    pinned = getattr(args, "backend_digest", None)
    if pinned is not None and name is None:
        raise _Refused("--backend-digest is given only with --backend")
    backend = resolve_backend(name) if name is not None else None
    # The file is read afresh on every launch, so an entry edited while a run is in progress
    # would otherwise start this agent on another address or key under the same name. Named
    # by the backend only: the entry's values are what a message must never quote.
    if pinned is not None and backend_digest(backend) != pinned:
        raise _Refused(f"the entry for backend {name!r} in the backends file changed since "
                       f"the run pinned it, so nothing was launched. Put the entry back as "
                       f"it was, or start a new run")
    literal, forwarded = [], []
    if backend is not None:
        origin = f"backend {args.backend!r}"
        literal += [(k, v, f"{origin} 'env'") for k, v in backend["env"].items()]
        forwarded += [(k, v, f"{origin} 'env_from_parent'")
                      for k, v in backend["env_from_parent"].items()]
    literal += [(k, v, "--env")
                for k, v in _flag_pairs(getattr(args, "env", None), "--env", False)]
    forwarded += [(k, v, "--env-from-parent")
                  for k, v in _flag_pairs(getattr(args, "env_from_parent", None),
                                          "--env-from-parent", True)]
    if not literal and not forwarded:
        return backend, None
    origins = {}
    for child, _value, origin in literal + forwarded:
        key = _env_key(child)
        if key in origins:
            raise _Refused(f"{child} is set by both {origins[key]} and {origin}; set it once")
        origins[key] = origin
    # The launching side only. The child's side is the harness's own name, normally unset in
    # the user's shell by design; checking it would refuse every mapped backend. Empty counts
    # as unset: an empty key fails at the provider minutes into a run instead of here.
    # Named by the child's side and where it came from, NEVER by the launching side: a key
    # pasted where that variable's name belongs can be shaped like a name (`fw_…`), passes the
    # name rule, and would be printed here and copied into a review report.
    unset = sorted({f"{child} (from {origin})" for child, parent, origin in forwarded
                    if not os.environ.get(parent)})
    if unset:
        raise _Refused(f"these credentials read a variable that is not set, or is empty, in "
                       f"this process's environment: {'; '.join(unset)}. Check the variable "
                       f"each one names and export it before the run")
    if os.name == "posix":
        # A value this platform's encoding cannot carry would raise inside the spawn, quoting
        # a character of it. Refused here by name instead.
        for child, value, origin in literal + [(c, "", o) for c, _p, o in forwarded]:
            try:
                os.fsencode(child)
                os.fsencode(value)
            except UnicodeEncodeError:
                raise _Refused(f"{child} from {origin} cannot be passed to the agent in this "
                               f"platform's filesystem encoding") from None
    env = os.environ.copy()
    for child, value, _origin in literal:
        env[_env_key(child)] = value
    for child, parent, _origin in forwarded:
        env[_env_key(child)] = os.environ[parent]
    return backend, env


def _is_verdict(obj):
    """True if ``obj`` is a dict carrying every required field in a usable shape.

    Key presence alone is not enough: a caller ITERATES ``findings`` to gate a merge, so an
    object whose ``findings`` is a number would be published and then crash downstream. The
    check stays structural rather than a full schema validation — a real verdict must never
    be discarded over a slip in one finding's field.
    """
    return (
        isinstance(obj, dict)
        and all(k in obj for k in VERDICT_KEYS)
        and isinstance(obj.get("findings"), list)
        and isinstance(obj.get("overall"), str)
    )


# How many `{` positions to try, counted back from the end. A verdict is asked for at the
# CLOSE of the review, so the tail is where it is; this bounds a pathological document
# (one `{` per byte) without changing the answer for any real transcript.
_MAX_VERDICT_SCAN_STARTS = 20000


def _scan_verdict(text):
    """The LAST complete verdict object embedded in ``text``, or None.

    Last wins: in a narrative the final object is the verdict, not a sketch from
    earlier in the reasoning. Handles a bare object, a fenced one, and one closing a
    paragraph of prose.
    """
    if not text:
        return None
    try:
        whole = json.loads(text.strip())
    except (ValueError, RecursionError):
        pass
    else:
        if _is_verdict(whole):
            return whole

    # Scan the `{` positions from the END and stop at the first verdict — semantically
    # identical to scanning forward and keeping the last hit, but it stops there instead of
    # decoding every candidate. The forward form attempted one raw_decode per `{` in a
    # transcript that routinely runs to megabytes, making it quadratic, and it runs AFTER
    # the supervision loop has exited, so neither --idle nor --deadline bounds it.
    #
    # RecursionError is caught alongside ValueError because raw_decode recurses once per
    # nesting level, and deeply nested JSON raises RecursionError, which is not a
    # ValueError. A candidate that raises it is skipped like any other that fails to decode.
    decoder = json.JSONDecoder()
    starts = [index for index, char in enumerate(text) if char == "{"]
    for index in reversed(starts[-_MAX_VERDICT_SCAN_STARTS:]):
        try:
            candidate, _ = decoder.raw_decode(text, index)
        except (ValueError, RecursionError):
            continue
        if _is_verdict(candidate):
            return candidate
    return None


def _extract_verdict(text, event=None):
    """Resolve the structured verdict, preferring the ENFORCED channel.

    The two rung-1 runtimes deliver a schema-validated object very differently, and only one
    puts it in the transcript:

      1. ``structured_output`` on the terminal result event, where a runtime honoring an
         inline schema flag puts the validated object. That runtime's assistant text stays
         PROSE, so a text scan alone would silently find nothing.
      2. The same event's ``result`` payload, carrying that object as a JSON string.
      3. A scan of the reviewer's own text — the unenforced path.

    Checked in that order so the enforced object always wins over anything the model typed.
    """
    if isinstance(event, dict):
        structured = event.get("structured_output")
        if _is_verdict(structured):
            return structured
        payload = event.get("result")
        if isinstance(payload, str):
            found = _scan_verdict(payload)
            if found is not None:
                return found
    return _scan_verdict(text)


KNOWN_SEVERITIES = ("blocker", "major", "minor", "nit")
BLOCKING_SEVERITIES = ("blocker", "major")


def _reconcile_blocking_count(verdict):
    """Correct ``blocking_count`` from the findings; return a note if it changed.

    A phase gate acts on this number, so a model that miscounts its own findings would
    under- or over-gate a merge. The count is *derived* — ``findings`` is the authority — so
    publishing a known-wrong number and merely warning would leave the trap armed.

    **Recounting FAILS CLOSED, because on the unenforced rungs the severity strings are
    unvalidated model output.** Matching them exactly would let an off-enum spelling
    ("Blocker", "critical") fall out of the tally and rewrite a two-blocker review to
    ``blocking_count: 0``. So severities compare case-insensitively, and two rules hold:

    1. An UNDERIVABLE count (any unrecognized severity) is never lowered, and never zero;
       the unknown value is named instead and a human decides.
    2. A POSITIVE claim is never lowered to zero even when every severity IS recognized. 0 is
       what a merge gate reads as clean, so it is floored at 1 — enough to stop the gate, not
       enough to assert findings nobody listed.

    The verdict is never withheld over this: dropping a real review because the model fumbled
    arithmetic would be worse than fixing it.
    """
    counted, unknown = 0, []
    for finding in verdict.get("findings", []):
        raw = finding.get("severity") if isinstance(finding, dict) else None
        severity = raw.strip().lower() if isinstance(raw, str) else None
        if severity in BLOCKING_SEVERITIES:
            counted += 1
        elif severity not in KNOWN_SEVERITIES:
            unknown.append("<missing>" if raw is None else str(raw))

    claimed = verdict.get("blocking_count")
    # A whole number the model spelled as 2.0 or "2" is a claim, not an absence. Read as an
    # absence it would fall past the positive-claim floor below, and a verdict saying two
    # blockers over an empty findings list would be published as 0 — what a gate reads as
    # clean.
    if isinstance(claimed, bool):
        claimed = None
    elif isinstance(claimed, float):
        claimed = int(claimed) if claimed.is_integer() else None
    elif isinstance(claimed, str):
        # `int()` decides, never `isdigit()`. "++2" survives an lstrip of the signs, "\u00b2"
        # IS a digit to Python, and a 5000-digit string is refused by the interpreter's own
        # limit. Passed by an `isdigit()` check, each would raise ValueError out of a review
        # that has ALREADY SUCCEEDED, and the finished work would be reported as a crash;
        # caught here, the claim is simply absent.
        try:
            claimed = int(claimed.strip())
        except ValueError:
            claimed = None
    elif not isinstance(claimed, int):
        claimed = None

    # Written back HERE, before any path can return. The published verdict promises an
    # integer and the equal-claim return below touches nothing — so a verdict claiming "1"
    # beside one blocking finding would agree with itself and go out as a string, which a
    # gate comparing numbers cannot read.
    if claimed is not None:
        verdict["blocking_count"] = claimed

    if unknown:
        # Cannot derive the count, so it must not be ZERO.
        #
        # `max(counted, claimed)` is not enough: a verdict whose findings are ALL off-enum
        # leaves both numbers at zero, so a review reporting one finding at severity
        # `critical` — the obvious word for a model to reach for, and not in the enum —
        # goes out as machine-clean and a gate merges it.
        #
        # Deliberately minimal. Counting every unknown AS blocking overshoots: three
        # non-issues spelled "informational" would gate a clean review on three phantom
        # blockers. Refusing to publish zero is the whole property a gate needs.
        floor = max(counted, 1)
        safe = floor if claimed is None else max(floor, claimed)
        verdict["blocking_count"] = safe
        listed = ", ".join(sorted(set(unknown))[:3])
        # Says what the two lines above actually do. Claiming "each was counted as
        # blocking" is the rule the paragraph above records as tried and REJECTED — and it
        # contradicted its own number: two unrecognized findings, "each counted", published
        # as 1. Worse the other way, a verdict with two real blockers beside a `critical`
        # would go out as `blocking_count: 2` asserting the unknowns were included, and a
        # reader reconciling the tally would fix the two blockers and treat the rest as done.
        return (
            f"{len(unknown)} finding(s) carry an unrecognized severity ({listed}); "
            f"blocking_count could not be derived from them, so the count was floored at "
            f"{safe} rather than lowered — the unrecognized findings are NOT in it; "
            f"gate on the findings"
        )

    if claimed == counted:
        return None

    if claimed is not None and claimed > 0 and counted == 0:
        # A POSITIVE claim over zero derivable blockers, every severity recognized. The
        # off-enum floor above cannot fire, so the recount would publish ZERO for a verdict
        # that just said 3 — the shape the unenforced rungs produce, where the model totals
        # the blockers it described in prose and then emits `findings: []`. ZERO is what a
        # merge gate reads as "clean", so publishing it turns a review reporting blockers
        # into a pass.
        #
        # Floored at 1, not raised to the claim: the findings are the authority, and
        # inventing `blocking_count: 3` over an empty array asserts three findings a human
        # would go looking for. 1 says only what is certain.
        verdict["blocking_count"] = 1
        return (
            f"blocking_count was {claimed!r} but no finding is recorded at "
            f"blocker/major severity — the verdict contradicts itself. Floored at 1 "
            f"rather than lowered to 0, which a gate reads as clean; the findings list "
            f"does NOT account for the {claimed} claimed — gate on the findings and "
            f"read the narrative"
        )

    verdict["blocking_count"] = counted
    return (
        f"blocking_count was {claimed!r} but {counted} finding(s) are blocker/major; "
        f"corrected to {counted} from the findings"
    )


def _same_path(first, second):
    """True if both strings name the same file, comparing resolved absolute paths.

    ``os.path.realpath`` rather than ``samefile``: neither path need exist yet, and this is
    asked before anything is written. It resolves symlinks and ``..``.

    Compared case-folded as well as exactly, because `findings.json` and `FINDINGS.JSON` are
    ONE file on Windows and macOS and the refusal has to fire there. ``str.lower`` rather
    than ``os.path.normcase``: normcase is the identity on POSIX, and macOS is POSIX with a
    case-insensitive volume by default. The cost on a case-sensitive filesystem is refusing
    an invocation naming two files differing only in case — a clear message rather than a
    deletion, and one behavior on every platform.
    """
    resolved_first, resolved_second = os.path.realpath(first), os.path.realpath(second)
    return (resolved_first == resolved_second
            or resolved_first.lower() == resolved_second.lower())


def _terminate(proc):
    """Best-effort kill of the child (its process group on POSIX); never raises.

    POSIX: SIGTERM then SIGKILL to the child's session group (start_new_session), which
    reaches ordinary grandchildren. A descendant that calls ``setsid()`` leaves that group
    and survives — and, still holding the stdout pipe, keeps the reader from seeing EOF, so
    the drain wait below runs its full timeout. The guarantee is group-wide, not absolute.

    **Both rungs go to the GROUP, and neither is conditional on the leader.** Returning as
    soon as ``proc.wait()`` succeeds after the SIGTERM is the common wedge: the leader
    exiting says nothing about descendants that inherited its pipes.

    Windows: the tree, via ``taskkill /F /T``, then the direct child. ``terminate()`` reaches
    what we spawned and nothing beneath it, and on Windows that is frequently a ``.cmd``
    shim — killing it leaves the model CLI running and spending.
    """
    if proc.poll() is not None:
        return
    if os.name != "posix":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass  # fall through to terminate/kill
    for hard in (False, True):
        try:
            if os.name == "posix":
                # The GROUP id is the child's pid — start_new_session made it the leader —
                # and never `os.getpgid`, which raises once `wait()` below has reaped that
                # leader, so it could not name the group for the SIGKILL rung while a
                # descendant still holds the inherited pipes.
                os.killpg(proc.pid, signal.SIGKILL if hard else signal.SIGTERM)
            else:
                if proc.poll() is not None:
                    return
                proc.kill() if hard else proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            # This rung could not signal; the next one still tries, since a group with no
            # leader can still hold members.
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # No early return on POSIX: the leader is reaped and the group may not be.


def _reap_group(proc):
    """Kill whatever is LEFT of the child's process group; never raises.

    :func:`_terminate` cannot do this: it returns immediately when the child is already gone,
    which is exactly the case here. The reviewer exited **cleanly** and a grandchild it left
    behind still holds the inherited stdout pipe, so the reader never sees EOF, the drain
    runs its full timeout, and the tail of a COMPLETED review goes missing.

    The group id is ``proc.pid``: ``start_new_session`` makes the child a group leader, and
    the GROUP outlives the leader while it still has members. ``os.getpgid`` is unusable
    because ``poll()`` has already reaped the child.

    POSIX only; on Windows this does nothing — said plainly because the function reads as
    platform-neutral and is not.
    """
    if os.name != "posix":
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _capture_result(line, state, lock):
    """Record the raw payload of any ``type == "result"`` event; last (terminal) one wins.

    Validity is decided later by ``_valid_verdict`` against the FINAL result, so a
    ``success`` followed by an ``error`` result correctly resolves to the error.
    """
    stripped = line.strip()
    if not stripped:
        return
    try:
        event = json.loads(stripped)
    except (ValueError, RecursionError):
        # RecursionError beside ValueError, as in _scan_verdict: the decoder recurses once
        # per nesting level, and it raised straight past a ValueError-only guard and killed
        # this reader thread, so every later event — the terminal one included — was lost.
        return
    if not isinstance(event, dict) or event.get("type") != "result":
        return
    # No bound of its own: the reader refuses any line over `--max-capture-bytes` before
    # it reaches here, so an event this holds is one the cap allowed whole.
    with lock:
        state["last_result"] = event


def _valid_verdict(event):
    """Return the verdict text iff ``event`` is an *affirmatively* successful result.

    Requires ``subtype == "success"`` (never an absent/unknown subtype) and ``is_error``
    not True, with a non-empty string payload. Anything else → None (caller falls open).
    """
    if not isinstance(event, dict):
        return None
    if event.get("subtype") != "success":
        return None
    if event.get("is_error") is True:
        return None
    payload = event.get("result")
    if not isinstance(payload, str) or not payload.strip():
        return None
    return payload


def _event_text(event):
    """Extract the assistant's human-visible text from one JSONL stream event.

    Handles both runtimes' *complete-message* events — Codex ``agent_message`` items and
    Claude ``assistant`` messages — and returns None for partial, reasoning, tool, and
    result events, so the transcript is the reviewer's full output with no duplication.
    """
    if not isinstance(event, dict):
        return None
    if event.get("type") == "item.completed":  # Codex --json
        # isinstance, not `or {}`: a truthy non-object — a string, a list — passes that guard
        # and raises AttributeError on the next line, which kills the reader thread.
        item = event.get("item")
        if not isinstance(item, dict):
            return None
        if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            return item["text"]
        return None
    if event.get("type") == "assistant":  # Claude stream-json
        if event.get("parent_tool_use_id"):  # forwarded sub-agent text, not the main reviewer
            return None
        message = event.get("message")
        if not isinstance(message, dict):
            return None
        parts = [b.get("text") for b in (message.get("content") or [])
                 if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
        return "".join(parts) or None
    return None


# --- the two opt-in bounds ----------------------------------------------------
# How much of the terminal event's error text `terminal_detail` may carry. A status line is
# read by a program, not scrolled by a person, and an unbounded field puts a whole failing
# payload into it.
TERMINAL_DETAIL_MAX_BYTES = 2000

# What the retained tail says about what is no longer in front of it. PREPENDED, never
# appended: a reply's closing object is its last non-whitespace content, and anything after
# it means there is no closing object at all — so a marker on the end would break every
# capped reply that was otherwise intact.
TRUNCATION_NOTICE = ("[review_runner] {dropped} byte(s) of earlier output were dropped to "
                     "stay within --max-capture-bytes; what follows is the retained tail "
                     "and is NOT the whole review")


def _bounded(text, limit):
    """``text`` cut to ``limit`` bytes of UTF-8, with an ellipsis where anything was cut."""
    raw = text.encode("utf-8", "replace")
    if len(raw) <= limit:
        return text
    # "ignore" rather than "replace": the cut lands wherever the byte count runs out, and a
    # half character at the end is a fragment nobody reads. The ellipsis is what says
    # something was dropped.
    return raw[:limit].decode("utf-8", "ignore") + "…"


def _terminal_detail_parts(event, limit=TERMINAL_DETAIL_MAX_BYTES):
    """The terminal event's own error text, and **which rule produced it**.

    ``(text, source)``, where ``source`` is ``"message"``, ``"error"`` or ``"event-type"``
    and both are ``None`` where the event carries nothing at all. One function rather than
    two, because a second walk of the same event would be a second contract to keep in step
    with this one.

    **The third rule's text is a name, not an explanation, and the source is how a caller
    tells them apart.** A failure whose event is ``{"type": "turn.failed"}`` explained
    itself nowhere — its reason went to stderr, if anywhere — and a caller that reads
    ``"turn.failed"`` as the failure's own account of itself can never see that. It then
    classifies an outage as an ordinary bad answer, every time, and whatever it does about
    repeated unexplained failures never fires.
    """
    if not isinstance(event, dict):
        return None, None
    text, source = None, None
    message = event.get("message")
    if isinstance(message, str) and message.strip():
        text, source = message, "message"
    else:
        error = event.get("error")
        if isinstance(error, dict):
            nested = error.get("message")
            if isinstance(nested, str) and nested.strip():
                text, source = nested, "error"
        elif isinstance(error, str) and error.strip():
            text, source = error, "error"
    if text is None:
        kind = event.get("type")
        if isinstance(kind, str) and kind.strip():
            text, source = kind, "event-type"
    if text is None:
        return None, None
    return _bounded(text.strip(), limit), source


def _terminal_detail(event, limit=TERMINAL_DETAIL_MAX_BYTES):
    """The terminal event's own error text, or ``None`` where the event carries none.

    **The extraction contract is stated rather than guessed at**, because a caller
    classifying a failure by this text needs to know what it is reading: the top-level
    ``message``, then a nested error's message, then the event type alone. Nothing reaches
    further — a scan for "the most error-looking string in the event" would hand a caller a
    field that means something different on each runtime, and a classification built on it
    would be wrong in a way nobody could see.

    The third rule is why a failure that produced a terminal event always has *some* detail:
    a caller can then read an ABSENT detail as "this failure explained itself nowhere",
    which is a different thing from a failure it can classify. Which rule answered is
    reported beside the text — see :func:`_terminal_detail_parts`.
    """
    return _terminal_detail_parts(event, limit)[0]


def _token_count(value):
    """``value`` where it is a usable token count, else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage(event, priced=True):
    """The tokens and cost the terminal event reports, or ``None`` where it reports none.

    ``input_tokens`` is every input token, cached or not, on both runtimes. They count it
    differently: Codex's own figure already includes the cached tokens, while Claude lists
    uncached, cache-read and cache-written tokens as three separate figures.

    ``cost_usd`` is the CLI's own figure, and ``None`` where it gives none, as Codex does.
    ``priced`` is false for an agent on a backend: the CLI prices tokens as its own
    provider's, which is not who billed them.
    """
    usage = event.get("usage") if isinstance(event, dict) else None
    if not isinstance(usage, dict):
        return None
    total, output = _token_count(usage.get("input_tokens")), _token_count(usage.get("output_tokens"))
    if total is None or output is None:
        return None
    if event.get("type") == "result":  # Claude
        cached = _token_count(usage.get("cache_read_input_tokens")) or 0
        total += cached + (_token_count(usage.get("cache_creation_input_tokens")) or 0)
    else:  # Codex
        cached = _token_count(usage.get("cached_input_tokens")) or 0
    cost = event.get("total_cost_usd") if priced else None
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) \
            or not 0 <= cost < float("inf"):
        cost = None
    return {"input_tokens": total, "cached_input_tokens": cached, "output_tokens": output,
            "cost_usd": cost}


def _noticed(text, state):
    """``text`` with the truncation notice in front of it where anything was dropped.

    One function for every publication a cap can shorten, so a reader is never told a review
    is whole by the file that is missing the most. Called with the lock held.
    """
    if text and state.get("capture_truncated"):
        return TRUNCATION_NOTICE.format(dropped=state.get("capture_dropped", 0)) + "\n\n" + text
    return text


def _bound_transcript(state):
    """Keep the retained assistant text inside the cap, dropping from the FRONT.

    From the front is the whole rule. The worker contract puts the answer at the END of a
    transcript, so dropping the tail silently turns a complete reply into one that stops
    mid-sentence and no caller can tell the two apart. Dropping the front loses context and
    keeps the answer, and the notice prepended to what is left says so.

    Called with the lock held.
    """
    cap = state.get("capture_cap")
    if not cap:
        return
    parts = state["transcript"]
    while parts and state.get("transcript_bytes", 0) > cap:
        before = state["transcript_bytes"]
        raw = parts[0].encode("utf-8", "replace")
        over = before - cap
        if len(raw) <= over:
            parts.pop(0)
            state["transcript_bytes"] -= len(raw)
            state["capture_dropped"] = state.get("capture_dropped", 0) + len(raw)
            continue
        # "ignore", so the kept tail is never LONGER than what was cut from it: a partial
        # character at the front is a fragment nobody reads, while rendering it as U+FFFD
        # can take more bytes than the cut removed.
        kept = raw[over:].decode("utf-8", "ignore")
        parts[0] = kept
        state["transcript_bytes"] -= (len(raw) - len(kept.encode("utf-8", "replace")))
        state["capture_dropped"] = state.get("capture_dropped", 0) + over
        # **A pass that removed nothing ends the loop.** This runs on a reader thread, so a
        # loop that cannot make progress is not a slow supervisor — it is one that never
        # reports at all, and the caller then waits out a deadline for an attempt that
        # finished. Being a few bytes over a cap is the smaller of the two by a long way.
        if state["transcript_bytes"] >= before:
            break
    if state.get("capture_dropped"):
        state["capture_truncated"] = True


def _retained_transcript(state):
    """The transcript as it will be published, with the truncation notice where one is due.

    One function for both publications — the successful review's findings and a failed run's
    preserved partial — because a notice on one and not the other is a reader being told the
    review is whole by the file that is missing the most.

    Called with the lock held.
    """
    return _noticed("\n\n".join(state["transcript"]).strip(), state)


def _capture_terminal(line, state, lock):
    """Note the reviewer's terminal success/failure from a result / turn event.

    Claude ends with a ``result`` event (``subtype``/``is_error``); Codex ends with
    ``turn.completed`` (ok) or ``turn.failed`` (failed). Last terminal wins. A partial
    transcript followed by a terminal failure must NOT be accepted as a verdict.
    """
    stripped = line.strip()
    if not stripped:
        return
    try:
        event = json.loads(stripped)
    except (ValueError, RecursionError):
        return
    if not isinstance(event, dict):
        return
    kind = event.get("type")
    verdict = None
    if kind == "result":  # Claude terminal
        verdict = "ok" if (event.get("subtype") == "success" and event.get("is_error") is not True) else "failed"
    elif kind == "turn.completed":  # Codex success terminal
        verdict = "ok"
    elif kind in ("turn.failed", "error"):  # Codex / generic failure terminal
        verdict = "failed"
    if verdict is not None:
        with lock:
            state["terminal"] = verdict
            # Keep the event itself, not just its ok/failed verdict: a runtime that honors
            # an inline schema flag returns the validated object on THIS event
            # (``structured_output``) while its assistant text stays prose. Held whole
            # without a bound of its own, because the reader refuses any line over the cap
            # before it reaches here.
            state["terminal_event"] = event


def _capture_transcript(line, state, lock):
    """Append one complete event's assistant text to the running transcript."""
    stripped = line.strip()
    if not stripped:
        return
    try:
        event = json.loads(stripped)
    except (ValueError, RecursionError):
        return
    text = _event_text(event)
    if text:
        with lock:
            state["transcript"].append(text)
            if state.get("capture_cap"):
                state["transcript_bytes"] = (state.get("transcript_bytes", 0)
                                             + len(text.encode("utf-8", "replace")))
                _bound_transcript(state)


def _consume_jsonl(line, mode, state, lock):
    """Feed one JSONL line to the capture appropriate for the result mode."""
    if mode == "stream-json-result-event":
        _capture_result(line, state, lock)
    elif mode == "stream-transcript":
        _capture_transcript(line, state, lock)
        _capture_terminal(line, state, lock)


def _display_decoder():
    """A UTF-8 decoder for the display log, carried ACROSS chunks.

    Module level so a test can drive prescribed chunk boundaries through the exact object the
    reader uses; racing a child's flushes against the reader thread would be
    scheduling-dependent, and a test that can pass against the regression proves nothing.

    Incremental, ``utf-8``, and ``"replace"`` so a genuinely undecodable byte still reaches
    the log as U+FFFD instead of raising inside a best-effort display path. Feed it every
    chunk in order and flush once at EOF with ``decode(b"", final=True)`` — the flush is what
    renders a sequence the child truncated.
    """
    return codecs.getincrementaldecoder("utf-8")("replace")


def _drain_stderr(stream, write_display, state, lock, done):
    """Tee the child's stderr to the display log; it never reaches the JSONL parser.

    Its own pipe, because merging it into stdout lets a warning land in the MIDDLE of a JSONL
    line: a pipe write above PIPE_BUF is not atomic, so the two descriptors interleave and
    the line stops parsing. When that line is the terminal result event, a completed review
    is reported as an error and thrown away.
    """
    decoder = _display_decoder()
    fd = stream.fileno()
    try:
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                # Tolerated only because nothing derives a fact from stderr: it reaches the
                # display log and nothing else, the liveness clock is stamped by the stdout
                # reader too, and no outcome is decided from what arrived here.
                break
            if not data:
                break
            with lock:
                state["last_activity"] = time.monotonic()
            write_display(decoder.decode(data))
    finally:
        tail = decoder.decode(b"", final=True)
        if tail:
            write_display(tail)
        done.set()


def _same_directory(first, second):
    """True when both names reach the same directory, asked by identity where the OS can say.

    `os.path.samefile` compares device and inode — file id on Windows — so a junction, a
    symlink and a differently cased spelling of one directory all answer true, while two
    directories that merely look alike on a case-sensitive filesystem answer false.

    NOT `_same_path`, which folds case unconditionally. That conservatism is right for output
    paths, where a false match costs a refusal the caller can read; here a false match costs
    the installed reviewer — the search rejects it and the review drops to a same-model rung
    over a program that was there all along.
    """
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):
        pass
    return (os.path.normcase(os.path.realpath(first))
            == os.path.normcase(os.path.realpath(second)))


def _which_outside_cwd(program, search_path):
    """Resolve `program` along `search_path`, never accepting a copy in the current directory.

    `shutil.which` cannot answer this: on Windows it searches the current directory first
    whatever path it is handed, so asking it a second time returns the same checkout copy.
    Entries are tried in order with the platform's executable extensions, and an entry that
    IS the current directory is skipped — the tree under review must never supply the
    program sent to read it.
    """
    cwd = os.getcwd()
    exts = [""]
    if os.name == "nt":
        # PATHEXT is ";"-separated on Windows whatever `os.pathsep` reads as here, and it
        # applies to a name that ALREADY carries an extension: `reviewer.v2` resolves to
        # `reviewer.v2.cmd`, exactly as the platform's own lookup does. Only a name already
        # ending in one of these extensions is taken as final.
        pathext = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
        suffix = os.path.splitext(program)[1]
        if not (suffix and any(suffix.lower() == e.lower() for e in pathext)):
            exts = pathext + [""]
    for entry in search_path.split(os.pathsep):
        if not entry:
            continue
        try:
            # IDENTITY, not spelling. `C:\\WORK\\repo` and a junction both name the current
            # directory while comparing unequal as text, and accepting one of those entries
            # runs the checkout's own copy — the single thing this search exists to prevent.
            if _same_directory(entry, cwd):
                continue
        except (OSError, ValueError):
            continue
        for ext in exts:
            candidate = os.path.join(entry, program + ext)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _open_display(path):
    """Open the display log for appending, or return None when the path cannot be one.

    Plain `open()` is wrong here for two reasons that are the same reason: it WAITS. Opening
    a FIFO blocks until a reader arrives, and once one goes away a full pipe blocks every
    write — so a supervisor told to log somewhere unusual stops dead, printing no status
    line and running neither the idle timer nor the deadline. That is precisely what the
    skill promises watching the log cannot do to a review.

    O_NONBLOCK makes both the open and the writes fail instead of waiting, and the handle is
    kept only while `fstat` reports a regular file. O_BINARY keeps Windows from translating
    newlines underneath the text layer, which would translate them again. The caller treats
    every display step as best-effort, so failing here costs the log and nothing else.

    A link at the path is never followed: a caller may name a display log inside a directory
    the agent can write to, and a link planted there would carry the agent's output to a file
    outside it. O_NOFOLLOW refuses one where it exists; elsewhere the name is inspected first.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow and os.path.islink(path):
        return None
    fd = os.open(path, flags | nofollow, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return open(fd, "a", encoding="utf-8", closefd=True)
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def _payload_complete(mode, state, lock):
    """Whether the reviewer's own end-of-stream marker is already in hand.

    A descendant holding the inherited stdout keeps the reader from EOF, and Windows has no
    process group to reap it with. Where the terminal event — or, in result-event mode, the
    result itself — has arrived, the stream ended and only the pipe is still open: a review
    that finished, reported as an error because a helper outlived it. External-file mode
    answers False, since its payload is the file and nothing in the stream speaks for it.
    """
    with lock:
        if mode == "stream-transcript":
            return state["terminal"] is not None
        if mode == "stream-json-result-event":
            return state["last_result"] is not None
    return False


# --- untrusted mode -----------------------------------------------------------
# `--untrusted` launches only a Claude session that can read and search files and do
# nothing else, or a Codex session the operating system confines to reading one
# directory, so a review of code the operator does not trust runs none of it. The check
# reads the FINAL argv, after every marker is filled, because a backend's `args` or a
# schema could otherwise add a flag after the caller's own command was judged.
#
# An allow-list, not a deny-list: a flag this list does not know is refused, so a flag a
# later CLI adds that widens the session cannot pass by being new.
UNTRUSTED_PROGRAM = "claude"
UNTRUSTED_TOOLS = ("Read", "Grep", "Glob")
UNTRUSTED_MCP_CONFIG = {"mcpServers": {}}
# No source at all, spelled `--setting-sources=` or `--setting-sources ""`. The project and
# local sources are files in the reviewed tree, whose hooks Claude Code runs as shell
# commands. The user's own file can hold an API key helper, which no hook switch turns
# off, and read grants (`additionalDirectories`, Read allow rules) that reach past the
# tree. Managed settings cannot be dropped from the command line, which is why the session
# also starts in an empty directory: a relative path in a managed hook finds nothing.
UNTRUSTED_SETTING_SOURCES = ""
# Hooks an enabled plugin defines run as shell commands too, and one may start a script in
# the reviewed tree. Flag settings outrank every file source, so this turns off hooks from
# all of them. Exactly this and nothing else: another key could name a command, such as an
# API key helper.
UNTRUSTED_SETTINGS = {"disableAllHooks": True}
_UNTRUSTED_SWITCHES = frozenset({
    "-p", "--print", "--verbose", "--include-partial-messages", "--strict-mcp-config",
    "--no-session-persistence", "--disable-slash-commands"})
_UNTRUSTED_VALUED = frozenset({
    "--tools", "--mcp-config", "--setting-sources", "--settings", "--output-format", "--model",
    "--fallback-model", "--permission-mode", "--permission-prompts", "--json-schema",
    "--append-system-prompt", "--system-prompt", "--max-turns", "--effort",
    "--max-budget-usd", "--session-id"})
# These take several values, up to the next flag.
_UNTRUSTED_LISTS = frozenset({"--add-dir", "--disallowedTools", "--disallowed-tools"})
# Every permission mode that does not approve anything on its own. The tool list already
# holds no tool that writes or runs, so this is a second wall, not the first.
_UNTRUSTED_PERMISSION_MODES = frozenset({"default", "manual", "plan", "dontAsk"})


def _program_name(program):
    """The program's bare name, as a Windows shim or executable spells it too."""
    name = os.path.basename(program).lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name


def _is_json_value(value, wanted):
    """Whether ``value`` is the JSON ``wanted``, inline or as an absolute path to a file
    holding it. A relative path is refused: the supervisor reads it from its own working
    directory and the reviewer from the one it starts in, so the two could read different
    files."""
    try:
        if _json_equal(json.loads(value), wanted):
            return True
    except (ValueError, RecursionError):
        pass
    if not _fully_qualified(value):
        return False
    try:
        return _json_equal(json.loads(Path(value).read_text(encoding="utf-8")), wanted)
    except (OSError, ValueError, RecursionError):
        return False


def _json_equal(found, wanted):
    """Equal as JSON values, type included. Python's ``==`` takes ``1`` and ``1.0`` for
    ``True``; Claude takes only a boolean for a switch and drops any other value, so a
    switch spelled ``1`` would pass a plain comparison and turn nothing off."""
    if type(found) is not type(wanted):
        return False
    if isinstance(wanted, dict):
        return (found.keys() == wanted.keys()
                and all(_json_equal(found[key], wanted[key]) for key in wanted))
    if isinstance(wanted, list):
        return (len(found) == len(wanted)
                and all(_json_equal(a, b) for a, b in zip(found, wanted)))
    return found == wanted


def _path_parts(path):
    """``path``'s parts, split at either slash, so a Windows spelling is read too."""
    return [part for part in re.split(r"[\\/]+", path) if part]


def _fully_qualified(path, pathmod=os.path):
    """Whether ``path`` names one place whatever the current drive: absolute, and on
    Windows with a drive or share as well. Python before 3.13 calls `\\review` absolute,
    and it names a different directory once the session starts on another drive."""
    if not pathmod.isabs(path):
        return False
    return pathmod is not ntpath or bool(ntpath.splitdrive(path)[0])


def _same_place(a, b):
    """Whether two resolved paths are one directory: by file identity where both exist,
    since a volume's case rules are its own, and by name where either does not."""
    try:
        return os.path.samestat(os.stat(a), os.stat(b))
    except OSError:
        return os.path.normcase(a) == os.path.normcase(b)


def _same_or_inside(path, directory):
    """Whether resolved ``path`` is ``directory`` or lies under it: some directory on the
    way from ``path`` up to its root is ``directory``."""
    while True:
        if _same_place(path, directory):
            return True
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent


def _too_wide(resolved):
    """Why a resolved directory is too wide to grant a reviewer, or ``None``: the root of a
    drive, the home directory, or a directory holding the home directory."""
    if os.path.dirname(resolved) == resolved:
        return "is the root of the file system"
    home = os.path.expanduser("~")
    if home != "~" and _same_or_inside(os.path.realpath(home), resolved):
        return "is the home directory or holds it"
    return None


def untrusted_read_problems(directory, *, exists=True):
    """Why ``directory`` cannot be one a read-only Claude is let read, or ``[]``: it must be
    absolute, climb nowhere, and be neither a root nor the home directory nor above it.
    ``exists`` asks that it be a directory now, which a launch does and the check made
    before a run is planned cannot."""
    if not directory or not _fully_qualified(directory, os.path):
        return [f"{directory!r} is not an absolute path with its drive"]
    if ".." in _path_parts(directory):
        return [f"{directory} climbs with `..`"]
    resolved = os.path.realpath(directory)
    wide = _too_wide(resolved)
    if wide:
        return [f"{directory} {wide}"]
    if exists and not os.path.isdir(resolved):
        return [f"{directory} is not a directory"]
    return []


def untrusted_argv_problems(cmd, cwd=None, reads=None):
    """Why ``cmd`` is neither a read-only Claude session with no connectors nor a confined,
    read-only Codex session, or ``[]``. ``cwd`` is the directory the session is launched
    in, where the caller knows it: a confined Codex may read that directory and no other.
    ``reads`` is the list of directories the caller let a Claude session read; ``None``
    judges each ``--add-dir`` by its shape alone."""
    if not cmd:
        return ["there is no command"]
    if _program_name(cmd[0]) == UNTRUSTED_CODEX_PROGRAM:
        return untrusted_codex_problems(cmd, cwd)
    return _untrusted_claude_problems(cmd, reads)


def _untrusted_claude_problems(cmd, reads=None):
    """Why ``cmd`` is not a read-only Claude session with no connectors, or ``[]``.

    The shape it admits: ``claude`` with ``--tools "Read,Grep,Glob"``,
    ``--strict-mcp-config``, ``--mcp-config`` naming the empty server list,
    ``--setting-sources=`` naming no source, ``--settings '{"disableAllHooks":true}'``,
    an ``--add-dir`` for each directory in ``reads`` and for nothing outside them, other
    flags from the allow-list above, then ``--`` and the prompt as the one argument after
    it. ``--mcp-config`` takes several values, so a prompt anywhere but after ``--`` would
    be read as a second config.
    """
    if not cmd:
        return ["there is no command"]
    problems = []
    if _program_name(cmd[0]) != UNTRUSTED_PROGRAM:
        problems.append(f"the program is {os.path.basename(cmd[0])!r}; untrusted mode "
                        f"launches only {UNTRUSTED_PROGRAM}, with a tool list that holds "
                        f"reading and searching alone, or a confined "
                        f"{UNTRUSTED_CODEX_PROGRAM}")
    rest = list(cmd[1:])
    if "--" not in rest:
        problems.append("there is no `--` before the prompt; --mcp-config takes several "
                        "values and would read the prompt as one")
        options, after = rest, []
    else:
        cut = rest.index("--")
        options, after = rest[:cut], rest[cut + 1:]
        if len(after) != 1 or not after[0].strip():
            problems.append(f"exactly one argument, the prompt, must follow `--` "
                            f"(found {len(after)})")
    seen = {}
    i = 0
    while i < len(options):
        part = options[i]
        flag, eq, inline = part.partition("=") if part.startswith("--") else (part, "", "")
        if flag in _UNTRUSTED_SWITCHES and not eq:
            seen.setdefault(flag, []).append(None)
            i += 1
        elif flag in _UNTRUSTED_VALUED:
            if eq:
                value, i = inline, i + 1
            elif i + 1 < len(options) and not options[i + 1].startswith("-"):
                value, i = options[i + 1], i + 2
            else:
                problems.append(f"{flag} has no value")
                i += 1
                continue
            seen.setdefault(flag, []).append(value)
        elif flag in _UNTRUSTED_LISTS:
            values = [inline] if eq else []
            i += 1
            while not eq and i < len(options) and not options[i].startswith("-"):
                values.append(options[i])
                i += 1
            # Claude takes the flag that follows an empty list as the list's first value,
            # so `--add-dir --strict-mcp-config` would silently drop the strict flag.
            if not values or not all(values):
                problems.append(f"{flag} has no value")
            seen.setdefault(flag, []).extend(values)
        elif part.startswith("-"):
            problems.append(f"{flag} is not a flag untrusted mode admits")
            i += 1
        else:
            problems.append(f"{part!r} stands before `--` as an argument of its own; the "
                            f"prompt goes after `--`, and anything else here could be "
                            f"read as a second server config")
            i += 1
    for flag in _UNTRUSTED_VALUED:
        if len(seen.get(flag, ())) > 1:
            problems.append(f"{flag} is given more than once")
    tools = seen.get("--tools", [])
    named = sorted(t for t in re.split(r"[,\s]+", tools[0]) if t) if tools else []
    if named != sorted(UNTRUSTED_TOOLS):
        problems.append(f"--tools must be exactly {','.join(UNTRUSTED_TOOLS)} "
                        f"(found {tools[0] if tools else 'nothing'})")
    if "--strict-mcp-config" not in seen:
        problems.append("--strict-mcp-config is missing, so the user's own MCP connectors "
                        "would load beside the read tools")
    configs = seen.get("--mcp-config", [])
    if len(configs) != 1 or not _is_json_value(configs[0], UNTRUSTED_MCP_CONFIG):
        problems.append('--mcp-config must name the empty server list, {"mcpServers":{}}, '
                        'inline or as an absolute path to a file holding it')
    sources = seen.get("--setting-sources", [])
    if sources != [UNTRUSTED_SETTING_SOURCES]:
        problems.append("--setting-sources must name no source (--setting-sources=): the "
                        "project and local settings are files in the reviewed tree whose "
                        "hooks run commands, and the user's own can hold an API key helper "
                        "and read grants beyond the tree")
    grants = seen.get("--add-dir", [])
    allowed = None if reads is None else [os.path.realpath(r) for r in reads]
    for grant in grants:
        shape = untrusted_read_problems(grant, exists=False)
        if shape:
            problems.extend(f"--add-dir {problem}" for problem in shape)
        elif allowed is not None and not any(
                _same_or_inside(os.path.realpath(grant), r) for r in allowed):
            problems.append(f"--add-dir {grant} is not a directory named with "
                            f"--untrusted-read, so the session could read outside what it "
                            f"was sent to review")
    for named in reads or ():
        if not any(_same_place(os.path.realpath(grant), os.path.realpath(named))
                   for grant in grants):
            problems.append(f"--untrusted-read {named} has no --add-dir, so the session "
                            f"could not read it; Claude starts in an empty directory")
    settings = seen.get("--settings", [])
    if len(settings) != 1 or not _is_json_value(settings[0], UNTRUSTED_SETTINGS):
        problems.append('--settings must be exactly {"disableAllHooks":true}, inline or as '
                        'an absolute path to a file holding it, with true a JSON boolean: '
                        'hooks from plugins run commands')
    for mode in seen.get("--permission-mode", []):
        if mode not in _UNTRUSTED_PERMISSION_MODES:
            problems.append(f"--permission-mode {mode} approves actions on its own")
    return problems


# --- the confined Codex ---------------------------------------------------------------
# Codex can read only through its shell, so an untrusted Codex is held by a permission
# profile, which the operating system enforces on every command the session runs: read
# access to the minimal system paths and to ONE absolute directory, no write, no network.
# `--sandbox` and `sandbox_mode` each replace that profile with the older sandbox, whose
# read-only mode reads the whole home directory, so neither is admitted in any spelling.
# The user's config and rules files are skipped, and every feature that reaches outside the
# machine or past the sandbox is switched off by name. An allow-list again: a flag, a
# setting or a feature switch it does not know is refused.
UNTRUSTED_CODEX_PROGRAM = "codex"
# Each reaches past the profile: a connector, a plugin, a browser, the desktop, an image
# service, a tool installer, a hook, or a harness tool that opens a file itself rather than
# through the sandboxed shell. An unknown name makes Codex refuse to start, which fails
# closed.
UNTRUSTED_CODEX_DISABLED = (
    "apps", "plugins", "remote_plugin", "browser_use", "browser_use_external",
    "in_app_browser", "computer_use", "image_generation", "tool_suggest",
    "skill_mcp_dependency_install", "hooks", "view_image")
_CODEX_SWITCHES = frozenset({"--json", "--ignore-user-config", "--ignore-rules",
                             "--skip-git-repo-check", "--ephemeral"})
# No `-o`/`--output-last-message`: Codex writes that file itself, outside the sandbox, over
# whatever is there.
_CODEX_VALUED = frozenset({"-c", "--config", "--disable", "-m", "--model", "--output-schema",
                           "-C", "--cd", "--color"})
# The settings it admits besides the profile's own, each fixed to the value that keeps the
# session closed, or free where any value only picks the model.
_CODEX_FIXED = {"approval_policy": "never", "web_search": "disabled"}
_CODEX_FREE = frozenset({"model", "model_reasoning_effort"})
_CODEX_PROFILE_NAME = re.compile(r"[A-Za-z0-9_-]+\Z")
_CODEX_MINIMAL = ":minimal"
# A profile path holding one of these is a pattern, not one directory.
_GLOB_CHARACTERS = frozenset("*?[]{}")
# **macOS lets a confined session read and write these whatever the profile grants**, unless
# the profile names them with no access: without these entries a command may list /tmp,
# read, change and create files there, and write /var/tmp; with them, none of that. The
# supervisor adds them on macOS, after the command is judged, so the
# spelling a caller writes is the same on every platform. Not on Linux, where bubblewrap
# already hides /tmp and an entry would also hide a reviewed directory under it, and not on
# Windows, where Codex refuses a POSIX path. review_panel_run.py keeps a copy for its
# pre-flight check; a test holds the two equal.
MACOS_DENIED = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp")


def _macos_denied_problem(readable, platform=None):
    """Why a confined Codex cannot read ``readable`` on this platform, or ``None``: on
    macOS a denied folder hides every directory under it, granted or not."""
    if (platform or sys.platform) != "darwin":
        return None
    real = os.path.realpath(readable)
    for denied in MACOS_DENIED:
        if _same_or_inside(real, os.path.realpath(denied)):
            return (f"{readable!r} lies under {denied}, which a confined codex cannot read on "
                    f"macOS; put the directory under review somewhere else")
    return None


# **Every command a confined session runs would otherwise see this process's whole
# environment**, secrets included: Codex's default policy passes a variable named
# *_API_KEY, *_SECRET or *_TOKEN to the shell like any other, and a session told by the
# reviewed tree to print them can put them in its report. `core` keeps the few a shell needs, such as PATH
# and HOME, and Codex itself keeps its own, so its sign-in still works. Added at launch on
# every platform, like MACOS_DENIED, and refused from a caller as any unknown setting is.
CODEX_SHELL_ENVIRONMENT = ("-c", "shell_environment_policy.inherit='core'")


def _is_elf(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def codex_program_file(exe):
    """The native Linux program that ``exe``, a resolved Codex, runs as, or ``None``.

    ``exe`` is that program itself, or npm's launcher script, whose own search is repeated
    here: Node looks for the platform's package in each ``node_modules`` from the launcher
    upward, and then the launcher tries ``vendor`` in its own package. Any other wrapper is
    not followed.
    """
    real = os.path.realpath(exe)
    if _is_elf(real):
        return real
    root = os.path.dirname(os.path.dirname(real))
    if os.path.basename(real) != "codex.js":
        return None
    try:
        with open(os.path.join(root, "package.json"), encoding="utf-8") as fh:
            if json.load(fh).get("name") != "@openai/codex":
                return None
    except (OSError, ValueError, AttributeError):
        return None
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(
        host_platform.machine().lower(), host_platform.machine().lower())
    package = {"x86_64": "codex-linux-x64", "aarch64": "codex-linux-arm64"}.get(machine)
    if package is None:
        return None
    vendor, folder = os.path.join(root, "vendor"), root
    while True:
        found = os.path.join(folder, "node_modules", "@openai", package)
        if os.path.isfile(os.path.join(found, "package.json")):
            vendor = os.path.join(found, "vendor")
            break
        if os.path.dirname(folder) == folder:
            break
        folder = os.path.dirname(folder)
    program = os.path.realpath(
        os.path.join(vendor, f"{machine}-unknown-linux-musl", "bin", "codex"))
    return program if _is_elf(program) else None


def confined_codex_grant(exe, platform=None):
    """The one file, besides the reviewed directory, that a confined ``exe`` must be let
    read, or ``None``.

    On Linux Codex's sandbox starts Codex's own program again inside the profile. Installed
    under the home directory, as nvm and npm put it, that program is hidden by the profile
    and no command can run. **One file, never its folder**: the program is all the sandbox
    needs, and a folder could hold something of the user's. It is found from the program
    being launched, so neither the caller nor the reviewed tree names it. A path that cannot
    be spelled in a single-quoted TOML string, or that reads as a pattern, is not granted;
    the sandbox then refuses to start, which fails closed."""
    if not (platform or sys.platform).startswith("linux"):
        return None
    program = codex_program_file(exe)
    if program is None or "'" in program or not program.isprintable() \
            or set(program) & _GLOB_CHARACTERS:
        return None
    return program


def confined_codex_launch_argv(cmd, platform=None):
    """``cmd``, an admitted confined Codex, as it launches: its shell commands get the
    core environment alone. Its profile's filesystem table also gives each of MACOS_DENIED
    no access on macOS, and on Linux grants read on Codex's own program file."""
    out = list(cmd)
    # Options only: what follows `--` is the prompt, which may hold any text.
    end = out.index("--") if "--" in out else len(out)
    entries = []
    if (platform or sys.platform) == "darwin":
        entries = [f"'{path}'='none'" for path in MACOS_DENIED]
    program = confined_codex_grant(cmd[0], platform)
    if program is not None:
        entries.append(f"'{program}'='read'")
    if entries:
        for i, part in enumerate(out[:end]):
            head, sep, value = (part.partition("=") if part.startswith("--config=")
                                else ("", "", part))
            key, eq, table = value.partition("=")
            if eq and re.fullmatch(r"permissions\.[A-Za-z0-9_-]+\.filesystem", key.strip()) \
                    and table.rstrip().endswith("}"):
                body = table.rstrip()[:-1].rstrip()
                joined = ", ".join(entries) if body.endswith("{") else ", " + ", ".join(entries)
                out[i] = head + sep + key + eq + body + joined + "}"
    return out[:end] + list(CODEX_SHELL_ENVIRONMENT) + out[end:]


def _toml_string(text, at):
    """The TOML string starting at ``text[at]`` and the index after it, or ``None``."""
    quote = text[at:at + 1]
    if quote == "'":
        end = text.find("'", at + 1)
        if end < 0 or "\n" in text[at + 1:end]:
            return None
        return text[at + 1:end], end + 1
    if quote != '"':
        return None
    i = at + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            try:
                return json.loads(text[at:i + 1]), i + 1
            except ValueError:
                return None
        i += 1
    return None


def _toml_value(text):
    """A ``-c`` value as Codex reads it: TOML where it parses, else the raw text.

    Only the shapes this check admits are parsed: a string, a boolean, and an inline table
    of string keys to strings. Anything else is returned as ``_UNPARSED``, which no rule
    accepts, so a value this reads differently from Codex is refused, never admitted.
    """
    text = text.strip()
    if text in ("true", "false"):
        return text == "true"
    if text[:1] in ("'", '"'):
        found = _toml_string(text, 0)
        return found[0] if found and found[1] == len(text) else _UNPARSED
    if text[:1] == "{":
        table, i = {}, 1
        while True:
            while i < len(text) and text[i] in " \t":
                i += 1
            if text[i:i + 1] == "}" and not table:
                return table if i + 1 == len(text) else _UNPARSED
            key = _toml_string(text, i)
            if key is None:
                bare = re.match(r"[A-Za-z0-9_-]+", text[i:])
                if not bare:
                    return _UNPARSED
                key = (bare.group(0), i + bare.end())
            name, i = key
            match = re.match(r"[ \t]*=[ \t]*", text[i:])
            if not match:
                return _UNPARSED
            value = _toml_string(text, i + match.end())
            if value is None or name in table:
                return _UNPARSED
            table[name], i = value
            match = re.match(r"[ \t]*([,}])", text[i:])
            if not match:
                return _UNPARSED
            i += match.end()
            if match.group(1) == "}":
                return table if i == len(text) else _UNPARSED
    # Not TOML Codex would parse as anything this admits; a bare word is Codex's literal.
    return text if re.fullmatch(r"[A-Za-z0-9_.:-]+", text) else _UNPARSED


_UNPARSED = object()


def _same_directory_path(one, two):
    """Whether two absolute paths name one directory, spelled alike or resolved alike."""
    try:
        return (os.path.normcase(os.path.normpath(one)) == os.path.normcase(os.path.normpath(two))
                or os.path.realpath(one) == os.path.realpath(two))
    except (OSError, ValueError):
        return False


def _readable_directory_problem(path):
    """Why ``path`` is not one absolute directory a confined session may read, or ``None``."""
    if path.startswith(("~", ":")):
        return f"{path!r} is a special path, not one directory"
    if not os.path.isabs(path):
        return (f"{path!r} is relative, and the session would resolve it against a "
                f"directory of its own choosing")
    if set(path) & _GLOB_CHARACTERS:
        return f"{path!r} is a pattern, not one directory"
    if ".." in re.split(r"[\\/]", path):
        return f"{path!r} climbs with `..`"
    normal = os.path.normpath(path)
    if os.path.dirname(normal) == normal:
        return f"{path!r} is the root of a file system"
    home = os.path.expanduser("~")
    if home != "~":
        mine, theirs = (os.path.normcase(os.path.realpath(p)) for p in (normal, home))
        if theirs == mine or theirs.startswith(os.path.join(mine, "")):
            return f"{path!r} holds the home directory"
    return None


def untrusted_codex_problems(cmd, cwd=None, platform=None):
    """Why ``cmd`` is not a confined, read-only Codex session, or ``[]``.

    The shape it admits::

        codex exec --json --ignore-user-config --ignore-rules
            -c approval_policy='never' -c default_permissions='<p>'
            -c "permissions.<p>.filesystem={':minimal'='read', '<DIR>'='read'}"
            -c permissions.<p>.network.enabled=false -c web_search='disabled'
            --disable <each of UNTRUSTED_CODEX_DISABLED> --skip-git-repo-check
            -C <DIR> -- "<prompt>"

    ``<DIR>`` is one absolute directory, and where ``cwd`` is given it must be that one.
    On macOS it may not lie under one of MACOS_DENIED, which the launch denies.
    The prompt follows ``--`` so that no word of it can be read as a subcommand.
    """
    problems = []
    if len(cmd) < 2 or cmd[1] != "exec":
        problems.append("a confined codex runs `codex exec` and no other subcommand")
    rest = list(cmd[2:])
    if "--" not in rest:
        problems.append("there is no `--` before the prompt")
        options, after = rest, []
    else:
        cut = rest.index("--")
        options, after = rest[:cut], rest[cut + 1:]
        if len(after) != 1 or not after[0].strip():
            problems.append(f"exactly one argument, the prompt, must follow `--` "
                            f"(found {len(after)})")
    seen, settings, disabled = set(), {}, set()
    i = 0
    while i < len(options):
        part = options[i]
        flag, eq, inline = part.partition("=") if part.startswith("--") else (part, "", "")
        if flag in _CODEX_SWITCHES and not eq:
            seen.add(flag)
            i += 1
            continue
        if flag not in _CODEX_VALUED:
            problems.append(f"{flag!r} is not a flag a confined codex admits"
                            if part.startswith("-") else
                            f"{part!r} stands before `--` as an argument of its own, where "
                            f"codex could read it as a subcommand")
            i += 1
            continue
        if eq:
            value, i = inline, i + 1
        elif i + 1 < len(options):
            value, i = options[i + 1], i + 2
        else:
            problems.append(f"{flag} has no value")
            break
        if flag == "--disable":
            disabled.add(value)
        elif flag in ("-c", "--config"):
            key, sep, raw = value.partition("=")
            if not sep or not key or key != key.strip():
                problems.append(f"-c {value!r} is not a key=value setting")
            elif key in settings:
                problems.append(f"-c {key} is given more than once")
            else:
                settings[key] = _toml_value(raw)
        else:
            canonical = {"--model": "-m", "--cd": "-C"}.get(
                flag, flag)
            if canonical in settings:
                problems.append(f"{flag} is given more than once")
            settings[canonical] = value
    for flag, what in (("--ignore-user-config", "the user's config, with its servers and "
                                                "hooks,"),
                       ("--ignore-rules", "the execution rules of the user and the tree")):
        if flag not in seen:
            problems.append(f"{flag} is missing, so {what} would load")
    for key, wanted in _CODEX_FIXED.items():
        if settings.get(key) != wanted:
            problems.append(f"-c {key} must be {wanted!r}")
    profile = settings.get("default_permissions")
    if not isinstance(profile, str) or not _CODEX_PROFILE_NAME.match(profile):
        problems.append("-c default_permissions must name the session's own permission "
                        "profile, defined in this command")
        profile = None
    filesystem = settings.get(f"permissions.{profile}.filesystem") if profile else None
    readable = None
    if not isinstance(filesystem, dict):
        problems.append(f"-c permissions.{profile or '<profile>'}.filesystem must be an "
                        f"inline table granting read to {_CODEX_MINIMAL!r} and one absolute "
                        f"directory")
    else:
        others = [path for path in filesystem if path != _CODEX_MINIMAL]
        if filesystem.get(_CODEX_MINIMAL) != "read":
            problems.append(f"the profile must grant {_CODEX_MINIMAL!r} read")
        if len(others) != 1:
            problems.append(f"the profile must grant exactly one directory besides "
                            f"{_CODEX_MINIMAL!r} (found {len(others)})")
        for path in others:
            if filesystem[path] != "read":
                problems.append(f"the profile grants {path!r} {filesystem[path]!r}, not read")
            reason = _readable_directory_problem(path) or _macos_denied_problem(path, platform)
            if reason:
                problems.append(reason)
        if len(others) == 1:
            readable = others[0]
    if profile and settings.get(f"permissions.{profile}.network.enabled") is not False:
        problems.append(f"-c permissions.{profile}.network.enabled must be false")
    admitted = set(_CODEX_FIXED) | _CODEX_FREE | {"-m", "-C", "--output-schema",
                                                  "--color", "default_permissions"}
    if profile:
        admitted |= {f"permissions.{profile}.filesystem",
                     f"permissions.{profile}.network.enabled"}
    for key, value in settings.items():
        if key.startswith("features."):
            # Switching a feature off narrows the session; on is never admitted.
            if value is not False:
                problems.append(f"-c {key} turns a feature on")
            else:
                disabled.add(key[len("features."):])
        elif key not in admitted:
            problems.append(f"-c {key} is not a setting a confined codex admits"
                            + ("; it replaces the permission profile with the older "
                               "sandbox" if key == "sandbox_mode" else ""))
    missing = [name for name in UNTRUSTED_CODEX_DISABLED if name not in disabled]
    if missing:
        problems.append(f"these features reach past the sandbox and must be switched off: "
                        f"{', '.join(f'--disable {name}' for name in missing)}")
    if "--output-schema" in settings and not os.path.isabs(settings["--output-schema"]):
        problems.append("--output-schema must be an absolute path: relative, it names a file "
                        "in the reviewed tree")
    cd = settings.get("-C")
    if cd is None:
        problems.append("-C is missing; the session's working directory must be the "
                        "directory it may read")
    elif readable is not None and not _same_directory_path(cd, readable):
        problems.append(f"-C {cd!r} is not the directory the profile lets it read")
    if cwd is not None and readable is not None and not _same_directory_path(
            os.path.abspath(cwd), readable):
        problems.append(f"the profile lets the session read {readable!r}, which is not the "
                        f"directory it is launched in")
    return problems


# Characters cmd.exe acts on when it re-reads a batch file's command line. Python's quoting
# leaves an argument without a space unquoted, so `Review&whoami` would start a second
# command.
_BATCH_SPECIALS = frozenset('&|<>^%!"\r\n')


def untrusted_batch_problems(cmd):
    """Why ``cmd``, whose program is already resolved, cannot go through a ``.cmd`` or
    ``.bat`` shim intact, or ``[]``. Windows starts a batch file through cmd.exe, which
    reparses the arguments; an argument holding none of its special characters reaches the
    program as it was judged. Inline JSON holds quotes, so a shim needs the file form."""
    if not cmd[0].lower().endswith((".cmd", ".bat")):
        return []
    return [f"argument {n} holds {''.join(sorted(set(part) & _BATCH_SPECIALS))!r}, which "
            f"cmd.exe reinterprets when it starts {os.path.basename(cmd[0])}; name JSON by "
            f"file and keep these characters out of the prompt"
            for n, part in enumerate(cmd[1:], 1) if set(part) & _BATCH_SPECIALS]


def _confined_codex_grant_command(argv):
    """`--confined-grant <program>`: print the file a confined launch of this resolved
    Codex is also let read, or null, and launch nothing. An engine that checks the
    confinement first asks here, so its check and the launch grant the same file."""
    if len(argv) != 2 or not os.path.isabs(argv[1]):
        return _emit("error", reason="--confined-grant takes one absolute path")
    return _emit("ok", grant=confined_codex_grant(argv[1]))


def _check_untrusted_command(argv):
    """`--check-untrusted -- <argv>`: judge an argv as `--untrusted` would and launch
    nothing, so an engine can refuse a command before it plans a run around it."""
    cmd = argv[argv.index("--") + 1:] if "--" in argv else []
    head = argv[1:argv.index("--")] if "--" in argv else argv[1:]
    # `--untrusted-read <dir>`, repeatable: the directories a launch will name. They need
    # not exist yet, since this is asked before the run that makes them is planned.
    reads, problems = [], []
    while head:
        if head[0] == "--untrusted-read" and len(head) > 1:
            reads.append(head[1])
            problems.extend(f"--untrusted-read {problem}"
                            for problem in untrusted_read_problems(head[1], exists=False))
            head = head[2:]
        else:
            problems.append(f"{head[0]!r} is not an option of --check-untrusted")
            head = head[1:]
    problems += untrusted_argv_problems(cmd, reads=reads if reads else None)
    if cmd and not problems:
        # Only the resolved name is read, never run, so a lookup that may search the
        # current directory decides nothing here but whether a shim's rules apply.
        program = cmd[0] if os.path.dirname(cmd[0]) else (shutil.which(cmd[0]) or cmd[0])
        problems = untrusted_batch_problems([program, *cmd[1:]])
    if problems:
        return _emit("error", reason="untrusted mode refuses this command: "
                                     + "; ".join(problems))
    return _emit("ok")


class _Refused(Exception):
    """A request this supervisor will not start, carrying the reason as its message."""


def _preflight(args, backend=None):
    """Check the request, resolve the reviewer program, prepare the output directories.

    Every answer here is reached BEFORE anything is created and before any signal handler is
    armed, and that is what lets a refusal be an exception: there is nothing to clean up, and
    nothing in here has to know how a status line is printed. `run` turns a `_Refused` into
    the one line it prints.

    Returns the reviewer command with `cmd[0]` resolved to an absolute path, and the reason
    the verdict file is unavailable — None when it is available, since a verdict that cannot
    be written is reported rather than fatal.
    """
    # THE OUTPUT PATHS MUST NOT ALREADY EXIST. That one rule is the whole ownership model.
    # A path that did not exist when the run started and exists now was brought into being
    # by THIS run, so it is the only thing the supervisor may ever remove — no git, no exit
    # codes, no ownership heuristics. The invariant it buys: a gate cannot read a previous
    # run's verdict as this one's, because a run that would have collided never started.
    #
    # EVERY pair, not just the two authoritative outputs. With `--display` omitted from the
    # comparison, pointing it at the `--findings` path lets the display handle wrap
    # start/end markers around the reviewer's write, and the supervisor then reads the
    # corrupted file as a successful result.
    for (first, first_flag), (second, second_flag) in itertools.combinations(
            ((args.findings, "--findings"), (args.verdict_json, "--verdict-json"),
             (args.display, "--display")), 2):
        if first and second and _same_path(first, second):
            raise _Refused((
                f"{first_flag} and {second_flag} name the same path, so they would "
                f"overwrite each other and whichever landed last would be read as both. "
                f"Give them separate paths"
            ))

    # A RELATIVE output path is refused when `--cwd` is given, rather than guessed at. The
    # child is launched with `cwd=args.cwd` while the supervisor resolves these paths against
    # its own working directory, so a relative path names two files: with `--cwd /repo
    # --findings findings.md` the child writes `/repo/findings.md` while the supervisor reads,
    # and checks for existence, `findings.md` in the launch directory.
    if args.cwd:
        for path, flag in ((args.findings, "--findings"),
                           (args.verdict_json, "--verdict-json"),
                           (args.display, "--display")):
            if path and not os.path.isabs(path):
                raise _Refused((
                    f"{flag} is relative ({path}) and --cwd is set, so the supervisor and "
                    f"the reviewer would resolve it against different directories. Pass "
                    f"an absolute path"
                ))


    # Two operations, deliberately, because they answer two different questions and the
    # ordering contract for one is not the ordering contract for the other.
    #
    # This is the REFUSAL: it runs before anything is created, so a colliding path is refused
    # and nothing else is attempted. `lexists`, so a dangling symlink counts as present
    # rather than being followed. It creates nothing.
    #
    # The CLAIM — exclusive creation, which is what actually establishes ownership — happens
    # later, immediately before the child can write.
    for path, flag in ((args.findings, "--findings"),
                       (args.verdict_json, "--verdict-json")):
        if path and os.path.lexists(path):
            raise _Refused((
                f"{flag} names {path}, which already exists. This supervisor writes only "
                f"files it creates and removes only those, so it will not take over a "
                f"path it did not make — whether that is source, someone else's output, "
                f"or a previous review. Delete it yourself if it is stale, or name a "
                f"path that does not exist"
            ))

    for name, val in (("--idle", args.idle), ("--deadline", args.deadline)):
        if not math.isfinite(val) or val <= 0:
            raise _Refused(f"{name} must be a finite positive number")

    # A cap of zero or less bounds everything to nothing, which is a run that can only ever
    # report an overflow. Refused here rather than acted on, so the caller learns it asked
    # for something that cannot succeed instead of reading a review that failed.
    if args.max_capture_bytes is not None and args.max_capture_bytes <= 0:
        raise _Refused("--max-capture-bytes must be a positive number of bytes")

    cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else list(args.cmd)
    if not cmd:
        raise _Refused("no reviewer command given")

    # Before the program is resolved: the harness check reads the name the caller wrote.
    cmd = _apply_backend(cmd, backend, getattr(args, "backend", None))

    cmd, schema_error = _substitute_schema(cmd, args.schema)
    if schema_error is not None:
        raise _Refused(schema_error)

    # After every marker is filled and before the program is resolved: what is judged is
    # what would run, and a refused command never reaches a PATH lookup.
    reads = getattr(args, "untrusted_read", None) or []
    if reads and not getattr(args, "untrusted", False):
        raise _Refused("--untrusted-read is given without --untrusted, so nothing would "
                       "hold the reviewer to it")
    if getattr(args, "untrusted", False):
        problems = [f"--untrusted-read {problem}" for named in reads
                    for problem in untrusted_read_problems(named)]
        problems += untrusted_argv_problems(cmd, args.cwd or os.getcwd(), reads=reads)
        if _program_name(cmd[0]) == UNTRUSTED_PROGRAM and args.cwd:
            # A hook or key helper the command line cannot remove, such as an
            # organization's, resolves a relative path against this directory.
            problems.append("--cwd is given; untrusted mode starts Claude in an empty "
                            "directory of its own and the reviewed tree reaches it only "
                            "through --untrusted-read and --add-dir")
        if problems:
            raise _Refused("untrusted mode refuses this command: " + "; ".join(problems))
    if getattr(args, "stdin_file", None) and not os.path.isfile(args.stdin_file):
        raise _Refused(f"--stdin-file {args.stdin_file} is not a file")

    # PATH only — never the current directory. On Windows `shutil.which` searches CWD first,
    # mirroring cmd.exe, and this supervisor's whole job is to review a checkout it does not
    # trust: a repository carrying `codex.exe` at its root would be RUN by the tool sent to
    # read it. An absolute or explicitly relative path stays honored — that is the caller
    # naming a binary, not a checkout supplying one.
    if os.path.dirname(cmd[0]):
        # ...unless `--cwd` is also given, because then "explicitly relative" names two
        # different files. `os.path.isfile` below answers relative to the SUPERVISOR's
        # directory; `Popen(cmd, cwd=...)` on POSIX execs after the chdir, so it resolves
        # against `--cwd` — one file checked, another run. Windows resolves against the
        # calling process's directory instead, so the platforms disagreed with each other.
        #
        # Refused rather than resolved against `--cwd`: that directory is the checkout under
        # review. A caller naming a program by path can name it absolutely.
        if args.cwd and not os.path.isabs(cmd[0]):
            raise _Refused((
                f"reviewer program {cmd[0]!r} is a relative path and --cwd was given, "
                f"so it names one file to check and another to run. Pass an absolute "
                f"path, or a bare program name to be found on PATH"
            ))
        exe = cmd[0] if os.path.isfile(cmd[0]) else None
    else:
        search_path = os.environ.get("PATH", os.defpath)
        exe = shutil.which(cmd[0], path=search_path)
        if exe is not None and _same_directory(os.path.dirname(os.path.abspath(exe)),
                                               os.getcwd()):
            if os.getcwd() not in search_path.split(os.pathsep):
                # The checkout's own copy, found because Windows searches the current
                # directory before PATH and not because anyone put it there. Search the REST
                # of PATH rather than reporting the program missing: a missing reviewer is a
                # launch error, which the skill falls open on to a same-model rung, and a
                # reviewer installed on PATH should still be found. The copy in the tree is
                # still never run.
                exe = _which_outside_cwd(cmd[0], search_path)
    if exe is None:
        raise _Refused(f"reviewer CLI not found on PATH: {cmd[0]}")
    # ABSOLUTE, so the child execs the exact file that was just checked. Without this a
    # relative PATH entry leaves `Popen` to redo the resolution under whatever directory it
    # runs in. The check and the exec have to name one file, on both platforms.
    confined = (getattr(args, "untrusted", False)
                and _program_name(cmd[0]) == UNTRUSTED_CODEX_PROGRAM)
    cmd[0] = os.path.abspath(exe)
    if confined:
        # Only now, since what it adds depends on which installed Codex this is.
        cmd = confined_codex_launch_argv(cmd)
    if getattr(args, "untrusted", False):
        problems = untrusted_batch_problems(cmd)
        if problems:
            raise _Refused("untrusted mode refuses this command: " + "; ".join(problems))

    # The findings directory is essential; a failure here is fatal.
    try:
        if args.findings:
            Path(args.findings).parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _Refused(f"setup failed: {exc}")

    # The verdict's directory is NOT essential, so it is made here rather than at the write:
    # the claim below opens the path with O_CREAT, which fails with ENOENT on a missing
    # parent and refused the WHOLE review over an output that is additive by contract. A
    # directory that cannot be made drops the verdict with a reason instead.
    verdict_unavailable = None
    if args.verdict_json:
        try:
            Path(args.verdict_json).parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            verdict_unavailable = f"could not create the verdict directory: {exc}"
    return cmd, verdict_unavailable


# The guard of the run in progress, for the one exit path that cannot reach it otherwise:
# an exception escaping `run` lands in `main`, which holds no reference to the guard the
# run armed. Set by `arm`, cleared by `restore`, read only there.
_ARMED = None


class _Interrupts:
    """Cancellation: the handlers, the files this run created, and the one status line.

    Everything about being interrupted is here — what to terminate, what to remove, and the
    rule that EXACTLY ONE JSON status line is printed however the run ends. Spread across
    `run`, that rule is easy to break three ways: printing nothing at all, printing twice, or
    marking itself reported before the line is out. It is one object so that there is one
    place to get it right.
    """

    def __init__(self):
        self.proc = None             # the child, once there is one worth terminating
        self.owned = []              # every path THIS run created, and the only ones it removes
        self.scratch = None          # the empty directory an untrusted Claude starts in
        self.payload = None          # the decided status, once its print is imminent
        self.reported = False        # the line is out; a handler must add nothing to it
        self.claiming = False        # mid-claim: record a signal, do not act on it
        self.spawning = False        # mid-spawn: likewise
        self.interrupted = None      # what a window recorded, for its owner to finish
        self.standing_aside = False  # the ONE-SHOT allowance while a status prints
        self._previous = []

    def arm(self):
        """Install the handlers, before anything exists that an interrupt would strand.

        A signal delivered before this is installed breaks both contracts at once: no JSON
        status printed, and — once there is a child — a reviewer left ORPHANED, since
        `start_new_session` has detached its signal fate from ours, so nothing reaps it and
        neither the idle clock nor the deadline governs it any more.
        """
        global _ARMED
        _ARMED = self
        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
            if sig is not None:
                try:
                    self._previous.append((sig, signal.signal(sig, self._on_signal)))
                except (ValueError, OSError):
                    pass  # not the main thread, or the platform disallows it — best effort

    def restore(self):
        """Put back whatever was installed before `arm`."""
        global _ARMED
        _ARMED = None
        for sig, previous in self._previous:
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError):
                pass

    def abandon(self):
        """What an exception nobody handled owes the child: stop it, then leave.

        The reviewer runs in a session of its own, so an exception that escapes `run` with
        the child alive — a status print that failed on a full disk, an error in routing —
        ends this process and leaves the reviewer running, spending, and governed by no
        clock. A caller then reads the exit as an ended execution, frees the slot, and can
        start a second reviewer beside the live one. Both rungs go to the group, as the
        signal path's cleanup does, and the files this run claimed are released the way any
        failed run releases them. Safe on a child already gone: each step is a no-op then.
        """
        child = self.proc
        if child is not None and child.poll() is None:
            _terminate(child)
            _reap_group(child)
        self.release()

    def claimed(self, path):
        """Record a path this run created, which is what makes removing it legitimate."""
        self.owned.append(Path(path))

    def release(self):
        """Remove what this run created, and only that.

        Every path recorded here was verified ABSENT at startup, so whatever stands there now
        was made by this run: there is nothing to decide. It is also what keeps
        refuse-if-it-exists from being a trap, since residue from a failed run would otherwise
        refuse the next attempt.
        """
        for created in self.owned:
            with contextlib.suppress(OSError):
                created.unlink()

    def report(self, status, **extra):
        """Print the one status line with the handler standing aside, then disarm.

        EVERY exit after `arm` goes through here. Storing the payload first is what tells
        `_on_signal` the print is imminent, so it steps aside rather than exiting silently;
        `_on_signal` reads `reported` as "the line is out" and exits without printing, so
        `reported` is set only after the print returns. `finally`, so a print that RAISES —
        a closed stdout — still leaves the caller's handlers as it found them.
        """
        self.payload = dict(status=status, **extra)
        try:
            return _emit(status, **extra)
        finally:
            self.reported = True
            self.restore()

    def deferred(self, child):
        """Finish what `_on_signal` recorded, now that the record it needed is complete."""
        name = (signal.Signals(self.interrupted).name if hasattr(signal, "Signals")
                else self.interrupted)
        if child is not None:
            _terminate(child)
            _reap_group(child)
        self.release()
        return self.report("error", reason=f"supervisor interrupted by {name}",
                           exit_code=child.poll() if child is not None else None)

    def _on_signal(self, signum, _frame):
        if self.reported:
            os._exit(1)  # status already emitted; never append a second one
        if self.payload is not None:
            # The run has decided its status and the print is the next thing that happens.
            # Let it: exiting here ends a COMPLETED review with no status line at all, and
            # printing the payload from here races that print and emits a second one.
            #
            # ONCE. Standing aside costs the microseconds a print takes — unless the print
            # cannot finish, as it cannot into a stdout nobody is draining, and then this
            # would make the supervisor unkillable. A caller that signals twice means it.
            if not self.standing_aside:
                self.standing_aside = True
                return
            os._exit(1)
        if self.claiming or self.spawning:
            # Mid-claim, or mid-spawn: in both, this handler would act on a record that is one
            # statement out of date — a file created but not yet recorded, a child that exists
            # but is not yet held here. Record the signal and return; the check after each of
            # those windows acts on it with the record complete.
            self.interrupted = signum
            return
        self.reported = True
        child = self.proc
        if child is not None:
            _terminate(child)
            # ...and then whatever the group still holds. `_terminate` returns immediately
            # when the leader is already gone, so on the signal path that early return was
            # the whole cleanup and a descendant still holding the inherited pipes survived
            # the supervisor by design. This is the function written for that case; the
            # normal exit path already calls it and the signal path did not.
            _reap_group(child)
        name = signal.Signals(signum).name if hasattr(signal, "Signals") else signum
        # The same cleanup a failed review does, because an interrupted review IS a failed one
        # and leaves the same residue. `os.unlink` is a single syscall and safe here: this
        # handler is already committed to `os._exit`, so a failure to remove leaves the
        # operator a file they can delete.
        for path in self.owned:
            try:
                os.unlink(path)
            except OSError:
                pass
        if self.scratch is not None:
            shutil.rmtree(self.scratch, ignore_errors=True)
        print(json.dumps({
            "status": "error",
            "reason": f"supervisor interrupted by {name}",
            "exit_code": child.poll() if child is not None else None,
        }), flush=True)
        os._exit(1)  # must not fall through into the normal reporting path


class _Stream:
    """The reviewer's output while it runs: two reader threads, the record they fill in, and
    the display log they tee to.

    ONE object because these are one mechanism, not a sequence of steps. The heartbeat the
    idle clock reads is stamped by the stdout reader on every chunk; the record the outcome is
    decided from is filled in by that same thread; and the display handle may be closed only
    once BOTH readers have finished with it. Handing those seven things between separate
    functions would describe them as independent, which is exactly what they are not.
    """

    def __init__(self, proc, args):
        self.proc = proc
        self.mode = args.result_mode
        # `capture_cap` lives in the shared record rather than being threaded through
        # `_consume_jsonl`: the capture functions are the only things that need it, they
        # already take this dict, and a caller that never passes the flag leaves it None and
        # reaches not one line of the bounding code. Every new key is read with `.get`, so a
        # record built without them — as a caller testing one step builds one — still works.
        self.cap = args.max_capture_bytes or None
        self.state = {"last_activity": time.monotonic(), "last_result": None,
                      "transcript": [], "terminal": None, "terminal_event": None,
                      "capture_cap": self.cap, "transcript_bytes": 0,
                      "capture_dropped": 0, "capture_truncated": False,
                      "capture_overflow": None, "display_bytes": 0,
                      "read_error": None, "raw": [], "raw_bytes": 0}
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.err_done = threading.Event()
        self.started = None
        # Constructed only AFTER a successful launch, so a failed launch leaves no unmatched
        # "start" marker in the log, and every display step here is best-effort.
        self.display_fh = None
        if args.display:
            try:
                Path(args.display).parent.mkdir(parents=True, exist_ok=True)
                self.display_fh = _open_display(args.display)  # append: never truncate a shared log
            except OSError:
                self.display_fh = None  # display is best-effort; never abort a review for it

    def write_display(self, text, bounded=True):
        """Tee ``text`` to the display log, inside the capture cap where one is set.

        ``bounded=False`` is this program's OWN markers — the start line and the end line
        carrying the status. The end marker is the display log's only completion signal and
        callers are told to treat it as one, so a cap that swallowed it would turn a
        finished review into a log that reads as a hang. What a cap is for is the reviewer's
        output, which is the part nobody can bound in advance.

        Two threads reach this — the stdout reader and the stderr drainer — so the running
        total is taken under the lock. Without it the cap is a race and the two threads
        overshoot it by whatever they happened to be holding.
        """
        if self.display_fh is None or not text:
            return
        if bounded and self.cap is not None:
            size = len(text.encode("utf-8", "replace"))
            with self.lock:
                written = self.state.get("display_bytes", 0)
                if written >= self.cap:
                    return
                self.state["display_bytes"] = written + size
                room = self.cap - written
            if size > room:
                text = (text.encode("utf-8", "replace")[:room].decode("utf-8", "ignore")
                        + f"\n[review_runner] display log capped at {self.cap} bytes; the "
                          f"rest of the reviewer's output is not logged\n")
        try:
            self.display_fh.write(text)
            self.display_fh.flush()
        except OSError:
            pass

    def start(self):
        """Start both readers, and the two clocks `watch` and the status line measure against.

        BOTH clocks start here rather than at construction. Opening the display log is I/O of
        unknown duration — a network path, a large append — and counting it as silence from
        the child would spend the first idle window before the child could speak into it, so a
        slow log alone could end a healthy review with `idle_timeout`.
        """
        self.write_display("[review_runner] start\n", bounded=False)
        self.state["last_activity"] = time.monotonic()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=_drain_stderr,
                         args=(self.proc.stderr, self.write_display, self.state, self.lock,
                               self.err_done), daemon=True).start()
        self.started = time.monotonic()

    def elapsed(self):
        """Seconds since the readers started, which is what the status line reports."""
        return 0.0 if self.started is None else time.monotonic() - self.started

    def _read_stdout(self):
        fd = self.proc.stdout.fileno()
        buf = b""
        # One decoder ACROSS chunks, because a read boundary falls wherever the bytes
        # happened to arrive — mid-character as readily as anywhere else. Decoding each
        # chunk on its own turns one em dash into three replacement characters in the log a
        # human reads. Reader-local: this thread is its only user, so it needs no lock.
        # Only the DISPLAY path needs this — the JSONL path accumulates raw bytes and
        # decodes whole lines, so a split inside a line never reaches it.
        display_decoder = _display_decoder()
        # A line this program could not hold whole is the one failure a cap must not hide.
        # Once it is set, reading CONTINUES — a reader that walked away would leave the child
        # blocked on a full pipe with nobody to notice — but nothing more is accumulated and
        # nothing more is parsed, because a transcript assembled out of the rest would be
        # shorter than the reviewer's own output with nothing to say so.
        overflowed = False
        try:
            while True:
                try:
                    data = os.read(fd, 65536)
                except OSError as exc:
                    # A FAILED READ IS NOT END OF STREAM. Breaking out silently sets `done`
                    # below on the way past, so the run is reported as drained and whatever
                    # arrived before the fault is published as the reviewer's whole answer —
                    # a review cut short by the machine, reported as one that finished.
                    # Recorded here and refused by `watch` and `_route_outcome`, which is
                    # where the two states can still be told apart.
                    with self.lock:
                        self.state["read_error"] = (
                            f"reading the reviewer's output failed: {exc}")
                    break
                if not data:
                    break
                with self.lock:
                    self.state["last_activity"] = time.monotonic()  # heartbeat per CHUNK, not per line
                self.write_display(display_decoder.decode(data))
                if self.mode == "raw-stdout":
                    if not overflowed:
                        overflowed = self._keep_raw(data)
                    continue
                if overflowed or self.mode not in ("stream-json-result-event",
                                                   "stream-transcript"):
                    continue
                buf += data
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    # **One rule for a line, wherever the read boundaries fell.** A line is
                    # over the cap or it is not, and the answer cannot depend on whether its
                    # newline arrived in the same read as its first byte. Judged only while
                    # pending, a line over the cap that arrived whole in one read was parsed
                    # and kept, while the same bytes split across two reads ended the run —
                    # two outcomes for one reviewer output, decided by pipe timing. A JSON
                    # line cannot be reframed: dropping part of it leaves a document that
                    # parses as something its author did not write, so a line this program
                    # will not hold whole is an overflow whether it has ended or not.
                    if self.cap is not None and len(raw) > self.cap:
                        overflowed = True
                        break
                    _consume_jsonl(raw.decode("utf-8", "replace"), self.mode,
                                   self.state, self.lock)
                if not overflowed and self.cap is not None and len(buf) > self.cap:
                    overflowed = True
                if overflowed:
                    buf = b""
                    with self.lock:
                        self.state["capture_overflow"] = (
                            f"one output line exceeded --max-capture-bytes ({self.cap}), "
                            f"and a line cannot be reframed")
            if (not overflowed and buf.strip()
                    and self.mode in ("stream-json-result-event", "stream-transcript")):
                _consume_jsonl(buf.decode("utf-8", "replace"), self.mode, self.state, self.lock)
        finally:
            # Flush whatever the decoder is still holding, on EVERY exit path. A child
            # killed mid-character leaves an incomplete sequence, and the decoder holds it
            # forever unless told the stream ended — so without this the tail disappears
            # from the log with nothing to say anything was lost.
            tail = display_decoder.decode(b"", final=True)
            if tail:
                self.write_display(tail)
            self.done.set()

    def _keep_raw(self, data):
        """Hold one chunk of a raw-stdout reply; return True once the reply is over the cap.

        The reply is kept whole or refused: bytes dropped from either end leave a reply its
        author did not write, with nothing in it to say so.
        """
        with self.lock:
            total = self.state["raw_bytes"] + len(data)
            if self.cap is not None and total > self.cap:
                self.state["raw"] = []
                self.state["capture_overflow"] = (
                    f"the reply exceeded --max-capture-bytes ({self.cap}), and a reply is "
                    f"never shortened")
                return True
            self.state["raw"].append(data)
            self.state["raw_bytes"] = total
        return False

    def watch(self, idle, deadline):
        """Poll until the reviewer exits or one of the two clocks runs out.

        Silence is measured from the last chunk that arrived, the deadline from the start, and
        neither is derived from the other: a reviewer that talks forever resets the first and
        never touches the second.
        """
        status, reason = "ok", None
        while self.proc.poll() is None:
            now = time.monotonic()
            with self.lock:
                silent = now - self.state["last_activity"]
                overflow = self.state.get("capture_overflow")
                read_failed = self.state.get("read_error")
            if read_failed and not _payload_complete(self.mode, self.state, self.lock):
                # The reader is gone, so nothing will stamp the heartbeat again and the idle
                # clock below would charge the child for silence that is this program's.
                # Ended here under the fault's own name: a storage or pipe failure is never
                # the reviewer's answer. Excused once the reviewer's own end-of-stream marker
                # is in hand, because then the stream is over and only the pipe is still open.
                status, reason = "error", read_failed
                _terminate(self.proc)
                break
            if overflow:
                # Ended here rather than left to finish: the rest of this run's output
                # cannot be parsed, so every second of it is spent against a result that
                # will be refused anyway. `_route_outcome` asks the same question for a
                # child that had already exited by the time the reader noticed.
                status, reason = "error", f"capture overflow: {overflow}"
                _terminate(self.proc)
                break
            if now - self.started >= deadline:
                status, reason = "deadline", f"no completion within {deadline:.0f}s"
                _terminate(self.proc)
                break
            if silent >= idle:
                status, reason = "idle_timeout", f"no output for {idle:.0f}s"
                _terminate(self.proc)
                break
            time.sleep(0.5)
        return status, reason

    def settle(self, status):
        """Wait for both readers, close what is safe to close, mark the log.

        Returns whether stdout drained, and the reviewer's exit code.
        """
        # Two waits rather than one 30s wait. A reader that has not hit EOF a few seconds after
        # the child exited is not slow — it is blocked on a descendant still holding the pipe —
        # so reap the group and give it the rest of the budget. Same 30s ceiling, and a single
        # wait spends all of it before reaping, which costs a completed review its tail.
        drained = self.done.wait(timeout=5)
        if not drained:
            _reap_group(self.proc)
            drained = self.done.wait(timeout=25)
        exit_code = self.proc.poll()
        err_drained = self.err_done.wait(timeout=5)
        if drained and not err_drained:
            # stdout reached EOF, so the reviewer itself is gone, and something still holds
            # stderr: the survivor _reap_group exists for, reached through the other pipe. The
            # stdout path above already does this; left alone here it kept running under an ok
            # status, still spending, and the display log is closed under its live writer.
            _reap_group(self.proc)
            err_drained = self.err_done.wait(timeout=25)
        if drained:
            # Only close the shared pipe once the reader has finished — no close-under-reader.
            try:
                self.proc.stdout.close()
            except OSError:
                pass
        if err_drained:
            try:
                self.proc.stderr.close()
            except OSError:
                pass
        if self.display_fh:
            # ALWAYS write the end marker, drained or not. It is the display log's only
            # completion signal and callers are told to treat it as one, so making it conditional
            # conflates three different states. `drained` is reported rather than implied.
            self.write_display(
                f"[review_runner] end status={status} exit={exit_code} drained={drained}\n",
                bounded=False,
            )
            # CLOSING, however, stays behind the drain guard. An undrained reader is still live
            # and a descendant holding the inherited pipe can wake it at any moment; closing the
            # handle underneath it turns that write into an uncaught ValueError and drops the
            # rest of the stream. Writing is best-effort and safe; closing is not.
            #
            # BOTH drains, not just stdout's — separate waits, separate threads, the SAME handle.
            # A reviewer that exits cleanly but leaves a helper holding the inherited stderr gives
            # drained=True with err_drained=False, and the close then lands under a live
            # _drain_stderr whose next write raises. The thread traceback prints AHEAD of the JSON
            # status line, so a caller capturing with 2>&1 reads a finished review as a hang.
            if drained and err_drained:
                try:
                    self.display_fh.close()
                except OSError:
                    pass
        return drained, exit_code


PARTIAL_SUFFIX = ".partial"
PARTIAL_ALTERNATES = 8


def _preserve_partial(findings_path, transcript, reason):
    """Keep a failed run's reviewer text beside ``--findings``; return its path or None.

    NOT the findings path. That path means "a review completed" — it is written only on
    success and reported only on success, so a caller may test the file rather than the
    status line and still be right. A truncated review written there is worse than none: a
    reviewer that reached three of twelve files and said "nothing wrong in what I read"
    reads as a clean review of all twelve. The text is still worth keeping, because a
    cross-model review that dies on a usage limit is expensive to lose and the display log
    is not on the correctness path.

    It is claimed with ``O_EXCL`` and **never** ``O_TRUNC``, and it is NOT recorded in
    ``owned`` — recording it would have ``release()`` delete the one file this whole function
    exists to leave behind, and the cleanup on failure is exactly what it opts out of.

    Claiming exclusively means it cannot write to a path that already holds something, so a
    second failed run in a directory holding the first one's remains takes the next free name
    — ``.partial.1``, ``.partial.2`` — rather than either overwriting or giving up. Both runs
    keep their text, which is the property this function is for. Writing in place would not:
    ``O_TRUNC`` on an existing ``.partial`` destroys the earlier failure's transcript, and on
    a hard link it destroys the file at the other end. ``O_EXCL`` also means a FIFO left at
    the path returns ``EEXIST`` at once instead of blocking the open until a reader arrives —
    a hang with nothing left to time it out, since this runs after the deadline loop has ended.

    The ``lstat`` refusal stays in front of the claim even though ``O_EXCL`` would reject a
    symlink on its own. It is what makes a link at the path report "not preserved" rather
    than quietly writing the text one name along: a link somebody else placed is a reason to
    stop, not a name collision to step around.

    Never fatal, never able to change the outcome. A run that failed and could not keep its
    text has still failed, and for the same reason.
    """
    base = str(findings_path) + PARTIAL_SUFFIX
    banner = (f"[review_runner] INCOMPLETE REVIEW — the run failed: {reason}\n"
              f"[review_runner] This is what the reviewer had produced when it stopped. It "
              f"is NOT a completed review and must not be read as one.\n\n")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        # `lstat`, not `Path.is_symlink()`, which answers False for everything it cannot
        # stat: a path whose kind is unknown would be written through the very link this
        # refuses to follow, on the platforms with no O_NOFOLLOW to catch it. ENOENT is the
        # only "not a link" this accepts; any other error leaves the text unpreserved, which
        # is the half of a best-effort that costs nothing but the text.
        try:
            mode = os.lstat(base).st_mode
        except FileNotFoundError:
            mode = 0
        if stat.S_ISLNK(mode):
            return None
        # Bounded, because a directory holding this many dead partials is a symptom and
        # walking it forever would be a second one. Giving up loses only the text.
        for candidate in (base, *(f"{base}.{n}" for n in range(1, PARTIAL_ALTERNATES + 1))):
            try:
                fd = os.open(candidate, flags, 0o666)   # the reply's text, like --findings
            except FileExistsError:
                continue     # a file, a FIFO, a symlink or a directory -- none of them ours
            try:
                os.write(fd, (banner + transcript + "\n").encode("utf-8", errors="replace"))
            finally:
                os.close(fd)
            return candidate
    except (OSError, ValueError):
        return None
    return None


def _read_verdict_file(path, size, cap):
    """The verdict file external-file mode produced, read inside the cap where one is set.

    **The file is the reviewer's own and is not this program's to shorten**, so nothing here
    rewrites it: it stays on disk exactly as the reviewer left it, and a caller reading it
    reads all of it. What a cap bounds is what this process HOLDS — a findings file of any
    size otherwise arrives whole in memory, four hundred supervisors at a time, which is the
    thing ``--max-capture-bytes`` exists to stop.

    The TAIL is what is read, because the only use of this text is the scan for the verdict
    object, and a closing object is a document's last content. And the run is NOT reported
    truncated for it: `capture_truncated` tells a caller that what was published is shorter
    than what the reviewer produced, and here the published answer is the untouched file.
    """
    if cap and size > cap:
        with open(path, "rb") as fh:
            fh.seek(size - cap)
            return fh.read().decode("utf-8", "replace")
    return path.read_text(encoding="utf-8", errors="replace")


def _write_reply(path, data):
    """Write a raw-stdout reply, byte for byte, to the path this run claimed.

    Bytes rather than text, so a reply that is not valid UTF-8 lands as the agent wrote it.
    **Never through a link.** A write-capable agent can put one at the path after the claim,
    and opening the path would follow it wherever O_NOFOLLOW does not exist (Windows),
    truncating the file it names. So the reply goes into a new file beside the path, created
    exclusively, and is moved over it: a move replaces a link, it never follows one.
    """
    folder = os.path.dirname(os.path.abspath(path))
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd, temp = None, None
    for n in range(100):
        temp = os.path.join(folder, f".reply-{os.getpid()}-{n}.tmp")
        try:
            # 0o666 less the umask, like any file the user makes: this becomes the reply the
            # caller reads, and a plan-duel plan is read by others on a shared host.
            fd = os.open(temp, flags, 0o666)
            break
        except FileExistsError:
            continue
    if fd is None:
        raise OSError(f"no free name to write the reply beside {path}")
    try:
        with open(fd, "wb") as fh:
            fh.write(data)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _route_outcome(args, status, reason, drained, exit_code, state, lock):
    """Decide the outcome from what actually arrived, and write it to ``--findings``.

    The four result modes disagree about what counts as the review — a final result event,
    the whole transcript, a file the reviewer wrote itself, or its plain stdout — and this is
    the only step that knows the difference. Returns the status, its reason, and the text that landed in
    ``--findings``, which is what a verdict is then extracted from.

    A status that arrived here already failed (an idle timeout, a deadline) is carried through
    untouched: this step only ever decides the outcome of a run that got as far as finishing.
    """
    findings_text = None  # what actually landed in --findings, for verdict extraction
    partial = None        # a failed run's reviewer text, kept under its own name
    # Every write below is REVIEWER-DERIVED text, and every one takes `errors="replace"` for
    # the same reason the reads on this path do. JSON permits an unpaired `\ud800` escape and
    # Python's decoder produces the lone surrogate faithfully, so it reaches here intact. A
    # plain `write_text` then raises `UnicodeEncodeError`, which the handler below reports as
    # `status: error` over a COMPLETED cross-model review — the outcome that sends a caller to
    # a same-model reviewer, the one trade the skill says must never be made. With
    # `errors="replace"` the surrogate is written as `?` instead, and the review stays ok.
    try:
        if status == "ok":
            with lock:
                overflow = state.get("capture_overflow")
                read_failed = state.get("read_error")
            if read_failed and not _payload_complete(args.result_mode, state, lock):
                # Asked before `drained`, which a failed read satisfies too — the reader sets
                # its done flag on every exit path — so an unreported read fault arrives here
                # looking exactly like a stream that ended.
                status, reason = "error", read_failed
            elif overflow:
                # Asked here as well as in the watch loop: a child that had already exited
                # when the reader hit the oversized line never reaches that loop again, and
                # the run would otherwise be reported ok over a stream this program stopped
                # parsing part-way.
                status, reason = "error", f"capture overflow: {overflow}"
            elif not drained and not _payload_complete(args.result_mode, state, lock):
                status, reason = "error", "reader did not drain child output"
            elif exit_code not in (0, None):
                status, reason = "error", f"reviewer exited {exit_code}"
            elif args.result_mode == "stream-json-result-event":
                with lock:
                    last = state["last_result"]
                payload = _valid_verdict(last) if last is not None else None
                if payload is None:
                    status, reason = "error", "no successful terminal result event"
                else:
                    # The notice goes in front of what is published, never on the end: this
                    # payload IS the reply, and anything after its closing object means the
                    # reply has no closing object at all.
                    with lock:
                        payload = _noticed(payload, state)
                    Path(args.findings).write_text(
                        payload, encoding="utf-8", errors="replace")
                    findings_text = payload
            elif args.result_mode == "stream-transcript":
                with lock:
                    transcript = _retained_transcript(state)
                    terminal = state["terminal"]
                    terminal_event = state["terminal_event"] or state["last_result"]
                if terminal != "ok":
                    status, reason = "error", "no successful terminal event — review incomplete or failed"
                elif not transcript:
                    # **An empty transcript with a verdict on the terminal event is a
                    # reply.** A runtime honoring an inline schema flag puts the validated
                    # object on that event and writes prose beside it only sometimes. The
                    # object is then the whole of the reviewer's output, and refusing it
                    # for the missing prose fails a run that answered — the same answer
                    # passes when a line of prose happens to come with it. So the object
                    # is what this mode publishes as the findings, and only its absence
                    # is "no text output".
                    enforced = _extract_verdict("", terminal_event)
                    if enforced is None:
                        status, reason = "error", "reviewer produced no text output"
                    else:
                        with lock:
                            payload = _noticed(json.dumps(enforced, indent=2), state)
                        Path(args.findings).write_text(
                            payload + "\n", encoding="utf-8", errors="replace")
                        findings_text = payload
                else:
                    # The FULL transcript stays the findings payload. The structured
                    # verdict is written alongside it, never in place of it: the
                    # reviewer's reasoning is what a human reads, and dropping it to
                    # keep only a parsed object would be a regression, not a
                    # simplification.
                    Path(args.findings).write_text(
                        transcript + "\n", encoding="utf-8", errors="replace")
                    findings_text = transcript
            elif args.result_mode == "raw-stdout":
                with lock:
                    data = b"".join(state["raw"])
                if not data:
                    status, reason = "error", "the agent printed no reply"
                else:
                    _write_reply(args.findings, data)
                    findings_text = data.decode("utf-8", "replace")
            else:  # external-file: require a fresh, non-empty verdict file
                fp = Path(args.findings)
                try:
                    size = fp.stat().st_size
                except FileNotFoundError:
                    # The only error that means the reviewer wrote nothing. `exists()`
                    # answers False for a path it cannot stat as well, and charging a
                    # storage fault to the reviewer as "no verdict" is how a caller counting
                    # bad answers spends an allowance on a failure that was never its own.
                    # Anything else falls to the routing failure below, named.
                    size = 0
                if size == 0:
                    status, reason = "error", "reviewer wrote no verdict"
                else:
                    findings_text = _read_verdict_file(fp, size,
                                                       args.max_capture_bytes or None)
    except (OSError, ValueError, RecursionError) as exc:
        # ValueError alongside OSError: `UnicodeEncodeError` and `UnicodeDecodeError` are
        # ValueErrors. The `errors="replace"` above should mean nothing here can raise one,
        # but if one does, it is caught here and reported as a named routing failure, with a
        # transcript-mode partial kept below, rather than escaping to the module-level
        # `except BaseException`, which reports only `unexpected: ...`. RecursionError for
        # the same reason: the verdict-only path serializes an object the decoder accepted,
        # and `json.dumps` recurses once per nesting level, so an object nested past the
        # encoder's limit is a routing failure with a name rather than an unexpected exit.
        status, reason = "error", f"routing failed: {exc}"
    # Whatever went wrong, the reviewer's own words are the expensive part. Kept for every
    # transcript-mode failure, not just a failed terminal event: an idle timeout and a
    # deadline arrive here already failed and carry the same half-written review.
    if status != "ok" and args.result_mode == "stream-transcript" and args.findings:
        with lock:
            transcript = _retained_transcript(state)
        if transcript:
            partial = _preserve_partial(args.findings, transcript, reason)
    return status, reason, findings_text, partial


def _publish_verdict(args, status, verdict_unavailable, findings_text, state, lock):
    """Extract the structured verdict and write it BESIDE the findings, never instead.

    Strictly additive and NEVER fatal. Enforcement exists only on the rung that has a CLI
    schema flag; the in-harness sub-agent rung has none, so a review that produced a good
    narrative but no parseable object is still a successful review, and the miss is reported
    rather than failing it. Returns the path written — None when nothing was — and the reason
    there is no verdict, which the caller reports as ``verdict_reason``.
    """
    verdict_path, verdict_reason = None, verdict_unavailable
    if args.verdict_json and status == "ok" and verdict_unavailable is None:
        with lock:
            terminal_event = state["terminal_event"] or state["last_result"]
        verdict = _extract_verdict(findings_text, terminal_event)
        if verdict is None:
            verdict_reason = "no verdict object matching the schema in the reviewer output"
        else:
            verdict_reason = _reconcile_blocking_count(verdict)
            try:
                Path(args.verdict_json).parent.mkdir(parents=True, exist_ok=True)
                Path(args.verdict_json).write_text(
                    json.dumps(verdict, indent=2) + "\n",
                    encoding="utf-8", errors="replace",
                )
                verdict_path = args.verdict_json
            # Same widening as the routing block above, and for the same reason. This one
            # is belt to that block's braces — `json.dumps` escapes a surrogate to ASCII, so
            # it cannot currently raise — but this write is REPORTED, never fatal, and it
            # must stay that way for every failure rather than for one kind of failure.
            # RecursionError beside the rest, for the same reason: `json.dumps` recurses
            # once per nesting level when it indents, and the decoder accepts objects deeper
            # than the encoder writes. This write is REPORTED, never fatal, and that has to
            # hold for every way it can fail rather than for the ones already seen.
            except (OSError, ValueError, RecursionError) as exc:
                verdict_reason = f"could not write the verdict file: {exc}"
    return verdict_path, verdict_reason


def run(args):
    try:
        backend, child_env = _launch_settings(args)
        cmd, verdict_unavailable = _preflight(args, backend)
    except _Refused as refusal:
        # Nothing has been created and no handler is armed yet, so a refusal is only ever
        # this one line.
        return _emit("error", reason=str(refusal))

    # An untrusted Claude starts in an empty directory made for it, never the reviewed
    # tree: the hooks and key helpers of managed settings still run, and a relative path in
    # one then names nothing. Removed when the session is over.
    launch_dir = None
    try:
        if getattr(args, "untrusted", False) and _program_name(cmd[0]) == UNTRUSTED_PROGRAM:
            try:
                launch_dir = tempfile.mkdtemp(prefix="review-runner-")
            except OSError as exc:
                return _emit("error", reason=f"could not make an empty directory to start "
                                             f"Claude in: {exc}")
            started = os.path.realpath(launch_dir)
            if any(_same_or_inside(started, os.path.realpath(named))
                   for named in args.untrusted_read or ()):
                return _emit("error", reason=f"the temporary directory {launch_dir} lies "
                                             f"inside a directory under review; point "
                                             f"TMPDIR (TEMP on Windows) somewhere else")
        return _supervise(args, cmd, child_env, verdict_unavailable, launch_dir)
    finally:
        if launch_dir is not None:
            shutil.rmtree(launch_dir, ignore_errors=True)


def _supervise(args, cmd, child_env, verdict_unavailable, launch_dir):
    """Launch the checked ``cmd`` and supervise it to its status line. ``launch_dir``, when
    set, is the working directory instead of ``--cwd``."""
    popen_kw = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,  # a reviewer that probes stdin gets EOF, never hangs
                    bufsize=0, cwd=launch_dir or args.cwd or None)
    # Passed only when something is set, so a run with no backend and no environment flag
    # launches exactly as before: the child inherits this process's environment.
    if child_env is not None:
        popen_kw["env"] = child_env
    if getattr(args, "untrusted", False):
        # An npm `.cmd` shim such as `claude.cmd` starts a bare `node`, and cmd.exe looks for
        # it in the working directory before PATH. A confined Codex works in the reviewed tree,
        # where a planted `node` could sit, so every untrusted child gets this variable, which
        # stops that search.
        popen_kw["env"] = {**(child_env if child_env is not None else os.environ),
                           "NoDefaultCurrentDirectoryInExePath": "1"}
    if os.name == "posix":
        popen_kw["start_new_session"] = True  # own process group, for a clean group kill
    # Armed BEFORE anything is claimed, which is earlier than the child needs and exactly
    # where the outputs need it: the claim below creates files, and a signal landing between
    # creating one and recording it left it on disk to refuse the retry.
    guard = _Interrupts()
    guard.scratch = launch_dir
    guard.arm()

    # Claimed HERE, after every other refusal and immediately before the child can write.
    # "Creates nothing when it refuses" is the promise, so the claim has to be the last thing
    # that happens before it stops being able to keep it — claiming earlier leaves empty files
    # behind on every refusal path, and the next attempt is rejected for a collision this
    # program caused.
    #
    # OWNERSHIP IS TAKEN, NOT OBSERVED. An existence check followed by writes by name is
    # check-then-act: between the two, anything may put a symlink at that path. An existence
    # check can say "nothing was here a moment ago"; it cannot say "this is mine".
    # `O_CREAT | O_EXCL` says both in one syscall, and POSIX requires it to fail on a symlink.
    #
    # The handle is closed immediately rather than held: in external-file mode the reviewer
    # writes this path itself, often by rename.
    # RECORDED across the claim rather than blocked: creating the file and recording it in
    # `owned` is one action written as two statements, and a handler firing in between exits
    # without removing a file it cannot see, leaving residue that refuses the retry. A signal
    # mask would close that window on POSIX and do nothing whatever on Windows, where the
    # handler runs just the same — and a mask that ever spanned the spawn would be inherited
    # by the reviewer.
    guard.claiming = True
    for path, flag in ((args.findings, "--findings"),
                       (None if verdict_unavailable else args.verdict_json, "--verdict-json")):
        if not path:
            continue
        try:
            # The umask's mode, not owner-only: the agent writes its answer into this file
            # and keeps its mode, and the answer is the user's to share.
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
        except FileExistsError:
            guard.release()
            # Cleaned up BEFORE reporting: a signal recorded during this refusal finds
            # nothing left to remove either way.
            guard.claiming = False
            return guard.report("error", reason=(
                f"{flag} names {path}, which already exists. This supervisor writes only "
                f"files it creates and removes only those, so it will not take over a "
                f"path it did not make — whether that is source, someone else's output, "
                f"or a previous review. Delete it yourself if it is stale, or name a "
                f"path that does not exist"
            ))
        except OSError as exc:
            guard.release()
            guard.claiming = False
            return guard.report("error", reason=f"{flag} ({path}) could not be created: {exc}")
        guard.claimed(path)
    guard.claiming = False
    if guard.interrupted is not None:
        return guard.deferred(None)

    # The spawn window is closed by RECORDING a signal, never by blocking one. Blocking here
    # looks right and is not: the child inherits the mask across fork and exec, so the
    # reviewer would start unable to handle the termination this supervisor later sends it,
    # and every cancellation would wait out the grace period and land as SIGKILL. Instead
    # the handler notes the signal while the child is invisible and returns, and the few
    # lines after the spawn do what it would have done.
    guard.spawning = True
    try:
        # A file, read to its end and then EOF, never hangs a reviewer that reads stdin. It
        # carries a task to a session that may read only one directory, which the file is
        # outside.
        if getattr(args, "stdin_file", None):
            with open(args.stdin_file, "rb") as handle:
                proc = subprocess.Popen(cmd, **{**popen_kw, "stdin": handle})
        else:
            proc = subprocess.Popen(cmd, **popen_kw)
    except (FileNotFoundError, OSError, ValueError) as exc:
        # ValueError as well: a NUL byte anywhere in the argv raises it rather than OSError,
        # and escaping here skipped the release of the claimed files and reported a crash
        # instead of a launch that failed.
        guard.spawning = False
        # Release the claimed outputs, exactly as a refused CLAIM already does. Taking
        # ownership and then failing to launch left two empty files behind — and the next
        # attempt refuses a path it did not create, so a retry failed for a reason that had
        # nothing to do with the retry. A bad `--cwd` is enough to reach this. Only files
        # THIS call created are removed, which is the same rule the refusal states.
        guard.release()
        return guard.report("error", reason=f"launch failed: {exc}")
    guard.proc = proc
    guard.spawning = False
    if guard.interrupted is not None:
        # A signal arrived while the child was invisible to the handler, which recorded it
        # and returned. There is something to terminate now.
        return guard.deferred(proc)


    stream = _Stream(proc, args)
    stream.start()
    status, reason = stream.watch(args.idle, args.deadline)
    drained, exit_code = stream.settle(status)

    status, reason, findings_text, partial_findings = _route_outcome(
        args, status, reason, drained, exit_code, stream.state, stream.lock)

    verdict_path, verdict_reason = _publish_verdict(
        args, status, verdict_unavailable, findings_text, stream.state, stream.lock)

    # The claim created this path empty to hold it. If no verdict was written into it, remove
    # it — "no verdict" means "no verdict file", and a caller that tests for the
    # file would otherwise read an empty one as a verdict that exists. Only where this run
    # CLAIMED it, though: a verdict whose directory could not be prepared is never claimed, and
    # deleting that path anyway removes a file this program did not create, which is the one
    # thing it promises never to do. Another writer can reach it while the review runs.
    if args.verdict_json and verdict_path is None and Path(args.verdict_json) in guard.owned:
        with contextlib.suppress(OSError):
            Path(args.verdict_json).unlink()

    extra = {}
    if args.verdict_json:
        extra = {"verdict": verdict_path, "verdict_reason": verdict_reason}
    # Reported only when one was written, so a run that kept nothing has the status line it
    # has always had. `findings` stays null on a failure: the two are different claims, and
    # a caller keying on `findings` must never see this path.
    if partial_findings:
        extra["partial_findings"] = partial_findings

    # **The two opt-in keys appear only for a caller that asked for them**, which is what
    # makes those flags additive. `partial_findings` is not one of them: it appears on any
    # failed transcript-mode run that kept text, flags or no flags, and a caller reading the
    # status line as a fixed set of keys should expect it there.
    #
    # `terminal_detail` is null where the failure explained itself NOWHERE — no terminal
    # event at all, which is what a reviewer writing its error to stderr leaves behind. That
    # is a distinct answer from a detail this program chose not to read, and a caller
    # classifying failures depends on being able to tell them apart.
    if args.status_detail:
        with stream.lock:
            event = stream.state.get("terminal_event") or stream.state.get("last_result")
        # Both keys, because the text alone cannot be classified. An event that carried no
        # error text at all is reported by NAME, and a caller reading that name as the
        # failure's account of itself cannot tell an outage from a bad answer — the source
        # says which of the three rules answered, so "turn.failed" is readable as the
        # failure explaining nothing rather than as an explanation.
        detail, source = _terminal_detail_parts(
            event, min(TERMINAL_DETAIL_MAX_BYTES, args.max_capture_bytes)
            if args.max_capture_bytes else TERMINAL_DETAIL_MAX_BYTES)
        extra["terminal_detail"] = detail
        extra["terminal_detail_source"] = source
        extra["usage"] = _usage(event, priced=not args.backend)
    if args.max_capture_bytes:
        # Whether anything was dropped, said in the status line rather than left for the
        # caller to find by reading the transcript for a marker. A caller deciding what a
        # reply's absence means needs the answer as data.
        with stream.lock:
            extra["capture_truncated"] = bool(stream.state.get("capture_truncated"))

    # A review that did not succeed leaves the workspace as it found it. `owned` is the only
    # deletion this program performs, and every path in it was verified ABSENT at startup —
    # so whatever is there now was created by this run. There is nothing to decide.
    #
    # It is also what keeps the refuse-if-it-exists rule from being a trap: without it a
    # failed review would leave files behind that block the next attempt.
    if status != "ok":
        guard.release()

    # Disarm before reporting. The child is already dead or drained, so the handlers have
    # nothing left to protect — and a signal arriving between here and process exit would
    # otherwise fire one and append a SECOND status line to a run that has already reported.
    # The `reported` flag alone would not close that window.
    # Stored BEFORE the disarm, so the window between deciding and printing is covered by
    # the handler rather than by luck: a signal there ended a finished review with an
    # interruption error and no status of its own.
    payload = dict(status=status, reason=reason, exit_code=exit_code,
                   elapsed_s=round(stream.elapsed(), 1),
                   findings=args.findings if status == "ok" else None, **extra)
    return guard.report(status, **{key: value for key, value in payload.items()
                              if key != "status"})


def _resolve_backend_command(head):
    """`--resolve-backend NAME`: print one backend's fields and exit, launching nothing.

    The one way another engine reads the backends file, so there is one parser of it. The
    output keeps this program's contract of one JSON status line.
    """
    ap = argparse.ArgumentParser(prog="review_runner.py --resolve-backend", add_help=False)
    ap.add_argument("--resolve-backend", required=True)
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            parsed = ap.parse_args(head)
    except SystemExit:
        return _emit("error", reason="--resolve-backend takes one name and no other option")
    try:
        backend = resolve_backend(parsed.resolve_backend)
    except _Refused as refusal:
        return _emit("error", reason=str(refusal))
    return _emit("ok", backend=backend)


def main(argv=None):
    # PIN THE ENCODING FIRST, before argparse can print anything. `--schema`'s help text
    # interpolates the ⟪…⟫ markers, so on a console that cannot represent them argparse's own
    # print raises UnicodeEncodeError *inside* parse_args — which `except SystemExit` does not
    # catch, turning a documented "prints usage" into `{"status": "error"}`. `stderr` needs it
    # too, because argparse writes usage errors there.
    #
    # No line buffering is requested: the stdout contract is one JSON line at exit, and a
    # stream rejecting that extra argument would take the encoding pin down with it. Guarded
    # and per-stream, because an in-process caller redirecting to StringIO has no
    # `reconfigure`.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, TypeError, ValueError, OSError):
            pass  # no reconfigure, a different signature, or a stream that refuses
    argv = sys.argv[1:] if argv is None else list(argv)
    # Only what precedes `--` is this program's: the agent's own argv may carry anything.
    head = argv[:argv.index("--")] if "--" in argv else argv
    if any(a == "--resolve-backend" or a.startswith("--resolve-backend=") for a in head):
        return _resolve_backend_command(head)
    if head[:1] == ["--check-untrusted"]:
        return _check_untrusted_command(argv)
    if head[:1] == ["--confined-grant"]:
        return _confined_codex_grant_command(argv)
    ap = argparse.ArgumentParser(
        description="Supervise one cross-model review.",
        epilog="Alone, --resolve-backend NAME prints the named backend's fields as "
               '{"status": "ok", "backend": {...}} and exits, launching nothing.')
    ap.add_argument("--idle", type=float, default=900.0,
                    help="idle/heartbeat timeout in seconds (kill on this much total silence)")
    ap.add_argument("--deadline", type=float, default=1800.0,
                    help="absolute wall-clock deadline in seconds (backstop)")
    ap.add_argument("--cwd", help="working directory to launch the reviewer in; with "
                                  "this set the reviewer program must be an absolute "
                                  "path or a bare name found on PATH, never a relative "
                                  "path")
    ap.add_argument("--display", help="optional path for the append-only display log")
    ap.add_argument("--findings", required=True,
                    help="path the authoritative verdict is written to / verified at. "
                         "Must NOT already exist: the supervisor only ever writes and "
                         "removes files it created")
    ap.add_argument("--schema",
                    help="path to the JSON Schema for the reviewer's structured verdict; "
                         f"substituted into the reviewer argv wherever {SCHEMA_PATH_MARKER} "
                         f"(as a file path) or {SCHEMA_JSON_MARKER} (as inline JSON) appears")
    ap.add_argument("--verdict-json",
                    help="optional path for the structured verdict extracted from the "
                         "reviewer's output; --findings still receives the full narrative. "
                         "Best-effort: a missing verdict is reported, never fatal. Must "
                         "not already exist, like --findings, and may not name the same "
                         "path")
    ap.add_argument("--result-mode", required=True,
                    choices=["external-file", "stream-json-result-event", "stream-transcript",
                             "raw-stdout"],
                    help="external-file: the child writes --findings itself; "
                         "stream-json-result-event: extract the final JSONL result event; "
                         "stream-transcript: concatenate all of the reviewer's message text; "
                         "raw-stdout: the child's stdout, byte for byte, is the reply")
    ap.add_argument("--status-detail", action="store_true",
                    help="add terminal_detail to the status line: the terminal event's own "
                         "error text — its top-level message, then a nested error's "
                         "message, then the event type alone — bounded, and null where the "
                         "failure explained itself nowhere. terminal_detail_source is added "
                         "beside it, naming which of those three answered, so an event name "
                         "is not read as an explanation. usage is added too: the tokens and "
                         "cost the terminal event reports, null where it reports none. "
                         "Opt-in: without it the status line "
                         "is exactly what it has always been")
    ap.add_argument("--max-capture-bytes", type=int, default=None,
                    help="cap each retained representation separately: any one output "
                         "line, the decoded reviewer text and the display log. Reviewer "
                         "text over the cap is dropped from the FRONT with a notice "
                         "prepended, and a single line over the cap ends the run rather "
                         "than shortening the transcript in silence, whether or not it had "
                         "ended. Opt-in: without it nothing is bounded and nothing is "
                         "counted")
    ap.add_argument("--backend",
                    help="name of a backend in the user's backends file "
                         f"({BACKENDS_ENV_VAR}, else ~/.portable-agent-skills/backends.json). "
                         "Its harness must match the program the agent argv launches; its "
                         f"model and args fill any {MODEL_MARKER} and {BACKEND_ARGS_MARKER} "
                         "left in that argv; its env and env_from_parent reach the agent")
    ap.add_argument("--backend-digest", metavar="HEX",
                    help="only with --backend: the digest of that backend's fields as "
                         "--resolve-backend printed them when the run began (sorted-key "
                         "JSON, SHA-256, first 16 hex characters). Refused before launch "
                         "when the entry no longer matches it")
    ap.add_argument("--env", action="append", metavar="NAME=VALUE",
                    help="repeatable: a literal setting for the agent's environment. Never "
                         "a secret, since argv is readable by anyone who can list processes; "
                         "a key goes through --env-from-parent")
    ap.add_argument("--env-from-parent", action="append", metavar="CHILD=PARENT",
                    help="repeatable: give the agent the value of this process's PARENT "
                         "variable under the name CHILD. Refused before launch when PARENT "
                         "is unset or empty")
    ap.add_argument("--untrusted", action="store_true",
                    help="refuse, before launch, any reviewer that is not claude started "
                         "with --tools Read,Grep,Glob, --strict-mcp-config, --mcp-config "
                         "naming the empty server list, --setting-sources= naming no "
                         "source, --settings naming {\"disableAllHooks\":true}, an "
                         "--add-dir for each --untrusted-read directory and no other, no "
                         "--cwd, and the prompt as the one argument after --, which this "
                         "supervisor starts in an empty directory of its own; or a codex "
                         "exec confined "
                         "by a permission profile to reading --cwd, system files "
                         "and, on Linux, its own program, with no network, no "
                         "user config or rules and every outward feature off. For code "
                         "nobody should run")
    ap.add_argument("--untrusted-read", action="append", metavar="DIR",
                    help="only with --untrusted, repeatable: a directory a Claude reviewer "
                         "may read, granted with --add-dir. Absolute, with no `..`, and "
                         "neither a root nor the home directory nor above it")
    ap.add_argument("--stdin-file",
                    help="give the reviewer this file on stdin instead of an empty one: "
                         "the way to hand a task to a session that cannot read the file")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="-- <reviewer argv ...>")
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        if exc.code not in (0, None):  # 2 = argparse usage error; keep the JSON contract
            print(json.dumps({"status": "error", "reason": "invalid runner invocation"}))
            return 1
        raise
    try:
        return run(args)
    except BaseException:
        # The child first, whatever the exception was. The catch-all below prints a status
        # and exits; done in that order the reviewer outlives this process in its own
        # session, and the status just printed tells the caller the execution ended.
        if _ARMED is not None:
            _ARMED.abandon()
        raise


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        # The normal exit path: main() has already printed the status contract, so re-raise
        # rather than reporting a second, bogus one. This clause must come first — SystemExit
        # is a BaseException, and catching it below would append a spurious
        # `{"status": "error", ...}` to every non-ok run.
        raise
    except BaseException as exc:  # never exit without emitting the JSON status contract
        # BaseException, not Exception: a Ctrl-C raises KeyboardInterrupt, which would
        # otherwise escape and leave the caller with no status line to read at all.
        print(json.dumps({"status": "error", "reason": f"unexpected: {exc!r}"}))
        sys.exit(1)
