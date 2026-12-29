# Dispatch

How a worker is launched, and by what. The driver performs all of it, so nobody reads this
to run a review: read it to write the adapter config, and to answer a run that stopped.

## The adapter config

The driver names no product anywhere. Each lane's command line arrives as **data** and the
driver only renders and runs it, so the same run works under any runtime whose CLI can be
spelled here. Permission is per unit rather than per lane — readers, clusterers and the
merge and its check read, while verifiers, the synthesis batches and the capability probe run
builds and reproductions and write — so each lane declares two commands.

```json
{
  "lanes": {
    "A": {
      "runtime": "runtime-a",
      "model": "model-a-v2",
      "account": "team-account",
      "adapter": "fresh worker processes of the driving runtime",
      "slots": 4,
      "provider_fault_patterns": ["usage limit", "rate limit", "5\\d\\d from the API"],
      "read_only": {
        "command": ["runtime-a", "exec", "--skip-repo-check", "--sandbox", "read-only",
                    "-C", "⟪cwd⟫", "⟪prompt⟫"],
        "permission": "read-only sandbox, enforced by the runtime",
        "result_mode": "stream-transcript",
        "idle": 900,
        "deadline": 3600
      },
      "write_capable": {
        "command": ["runtime-a", "exec", "--skip-repo-check", "--sandbox", "workspace-write",
                    "-C", "⟪cwd⟫", "⟪prompt⟫"],
        "permission": "writes confined to the disposable copy it is given"
      }
    },
    "B": {
      "runtime": "runtime-b",
      "model": "model-b-v1",
      "adapter": "the other runtime's command line",
      "read_only": {
        "command": ["runtime-b", "--print", "⟪prompt⟫", "--add-dir", "⟪input⟫", "--no-edits"],
        "permission": "edit tools blocked; an incidental write by a command judged read-only can still land"
      },
      "write_capable": {
        "command": ["runtime-b", "--print", "⟪prompt⟫", "--add-dir", "⟪input⟫",
                    "--add-dir", "⟪cwd⟫", "--allow-edits"],
        "permission": "writes confined to the disposable copy it is given"
      }
    }
  }
}
```

Lane B above takes every default.

**Every worker runs outside any git repository**: its working directory and input sit under
the run directory, which must be outside every repository. A runtime that refuses to start
outside a repository or a folder it trusts has to be told to skip that check in both of the
lane's commands — Codex's `exec` takes `--skip-git-repo-check` — or every attempt fails in
seconds and the lane pauses having read nothing. A runtime that reads only the directories
it is given needs `⟪input⟫` named in **both** commands: Claude Code refuses a read outside
them and exits 0, so each of its commands carries `--add-dir ⟪input⟫`. The preview warns
when a write-capable command lacks a marker its read-only command uses.

- `lanes` holds exactly `A` and `B`. `runtime`, `adapter` and both mode objects are
  required, and `model` unless a `backend` states it; `slots` defaults to 4, `account` to the
  backend's name or else `runtime`, and `provider_fault_patterns` to none.
- `slots` is how many of the lane's workers run at once, and it decides how long the run
  takes. The right number is the account's rate limit, so tell the owner the default and ask
  whether they want another; the preview marks a defaulted lane. A resume may change it,
  and `--slots N` on the command line sets every lane to `N` for that invocation without
  editing the config.
  Four is about 1.2 GB of worker processes over two lanes, at about 150 MB each.
  **Write-capable units run one at a time across both lanes whatever it says, unless
  `writers` says more**; the slots speed up the reading, auditing and clustering rounds,
  and every round of a job with `execution: false`, where no unit is write-capable.
  The preview prints each lane's share of the work.
- `writers`, beside `lanes`, is how many write-capable units run at once across both lanes,
  each lane still within its `slots`. It defaults to 1, because separate copies still share
  ports, caches and credentials; more is the operator's claim that their builds and runs do
  not collide, and the preview and the report print it. A resume may change it, and
  `--writers N` on the command line sets it for that invocation. The report prints the
  value of the driver that finished the run.
- `adapter` is free text and is rendered verbatim in the report, so write what a reader
  months later needs: the mechanism, not just the product.
- `account` is what an outage is counted against. Two lanes on one subscription share an
  account, and pausing one pauses both — which is correct, and the reason the key exists
  separately from `runtime`. A lane on a backend is on that provider's account, so its
  outage leaves a lane signed in to the same runtime running; state one `account` on both
  where they really share a provider. A lane with `env` and no backend must state its
  `account` where it would otherwise share one with a lane set up differently. The preview
  names each lane's account.
- `backend` names an entry in the user's backends file: the model, where it runs, with what
  credentials. `env` sets variables for the lane's workers; `env_from_parent` maps one a
  worker reads to the one here holding its value. The supervisor applies them to that lane
  alone, and no value is written into the run. Before anything is planned, a backend must be
  written for the program its commands launch and agree with any `model` the lane states,
  and every forwarded variable must be set.
- `provider_fault_patterns` are case-insensitive regular expressions matched against the
  terminal event's own error text. **The wording of a provider's refusal is the provider's
  to change**, so what counts as one lives here and never in the code. Declaring none is a
  valid answer: every failure is then the worker's until two of them explain nothing, which
  pauses the account anyway.
- `limits` sizes the units of verification, clustering and synthesis when each is planned.
  It takes `verification`, `clustering` and `synthesis`, each with `input_bytes` and
  `reply_bytes` (synthesis also `index_bytes`), and what it leaves out keeps the engine's
  default. `hard`, with `input_bytes` and `reply_bytes`, is the size this lane's model is
  known to take: a planning value above it is lowered to it, an item over it is listed and
  never dispatched, and the report names the stage that did not do it. The driver writes the merged values into the run as
  `limits.json`; a resume may change them, and only units planned afterwards follow. The
  merge and its check keep their own limits. The synthesis rounds after the batches run on
  the first lane under its `synthesis` limits, and a summary may run to a third of
  `input_bytes`: limits too small to hold two summaries in a unit stop the reduction, and
  the report says the overview is incomplete.
- Each mode object takes `command` and `permission`, and optionally `result_mode`
  (default `stream-transcript`), `idle` (900 s) and `deadline` (3600 s). An hour is not
  generous: a reader on a slower model can take more than half of one. A unit past its
  deadline is stopped and retried within its allowances, then reported as not answered;
  raise the limits for a slow model. These two are the driver's only time limits on one worker. A
  limit on tool use belongs in the command itself: Claude Code's print mode takes
  `--max-turns <n>` (not in its `--help`, but accepted), and Codex has no such flag, so the
  deadline is its bound. A worker cut off by it ends with no answer, and every retry meets
  the same limit, so set it well above what the scope and model need; `--max-turns 60` is a
  starting point for a review of one change. A resume may change
  a lane's commands whether or not the run paused; attempts launched after it use them.
- `permission` is free text too, and the report prints both modes side by side. The engine
  cannot verify a sandbox, so it renders the claim rather than a vocabulary it could not
  check — which means an inaccurate one is a false statement in the report.

**Two lanes on one runtime naming different models run at their own rung,
`one-runtime-two-models`, only when every command of both carries `⟪model⟫`** — the one
proof the named model reached the worker. The report then says both models, and that the
two shared one harness: its tools, system prompt and permission layer. Without the marker
the configuration is refused at startup, before anything is planned.

Two lanes on two runtimes naming the same model — two backends can point two runtimes at
one — run at `two-runtimes-one-model`: the report says two sessions of one model in two
tools, never both models.

### What the driver fills in

`⟪prompt⟫`, `⟪payload⟫`, `⟪schema⟫`, `⟪input⟫`, `⟪cwd⟫`, `⟪transcript⟫`, and two that are
optional: `⟪model⟫`, the lane's model, as an argument of its own or a setting's whole value
(`model=⟪model⟫`); and `⟪backend_args⟫`, the backend's `args`, as an argument of its own on a
lane that names a backend. A command using a
marker the driver does not fill is refused when the config is parsed; so is one carrying
neither `⟪prompt⟫` nor `⟪payload⟫`, which would launch a worker with nothing to do and fail
for a reason pointing nowhere near the missing task.

`⟪prompt⟫` is one line naming the payload by absolute path — *Read `<path>` in full and do
exactly what it says.* — and **never the payload itself**, which can pass the operating
system's argument limit and holds quotes, backticks and file names from the audited tree.
`⟪input⟫` and `⟪cwd⟫` are opaque per-attempt tokens: no argument a worker can read tells it
which lane found what.

### What the driver adds around the command

Every attempt is launched through the supervisor the diff-review skill ships,
found beside this one by default and overridable with `--supervisor`. The driver supplies
`--idle`, `--deadline`, `--cwd`, `--display`, `--findings`, `--result-mode`, the lane's
`--backend` and settings where it has them, and **both of the supervisor's opt-in flags**,
and neither is optional here:

- `--status-detail` puts the terminal event's own error text on the status line. Without it
  a quota refusal arrives as *the reviewer exited 1*, and every pending unit spends its
  allowance against an account that is already refusing. It also adds the tokens and cost the
  worker's CLI reported, which `status` totals. Codex reports no cost, and a lane on a
  backend shows none, because the CLI would price it as its own provider's. Under
  `external-file` neither is read, and the totals say those attempts reported nothing.
- `--max-capture-bytes` bounds each retained representation separately. Without it one
  worker's runaway output is held whole in the supervisor's memory, four hundred times over.
  Over the cap, assistant text is dropped **from the front** with the marker prepended, so a
  capped reply still ends in its closing object; a reply whose closing object was itself cut
  is infrastructure, never an older object promoted in its place. A single output line
  larger than the cap cannot be cut without changing what it says, so it ends the attempt
  as a capture overflow, which the driver also files as infrastructure and charges to
  nobody.

### Choosing a result mode

- `stream-transcript` — the supervisor concatenates the worker's message text and the
  driver takes the **last** JSON object in it, allowing a closing code fence. The default,
  and the one to reach for.
- `external-file` — the worker writes `⟪transcript⟫` itself. Use it where the runtime can
  be told to emit the object alone, with a schema flag pointed at the unit's own
  `⟪schema⟫`: the file is then copied rather than parsed out of prose.
- `stream-json-result-event` — the supervisor reads a terminal result event. Available, and
  the wrong choice here: an enforced object lands on that event for the reviewer schema the
  supervisor knows, not for a unit's.

**Never a verdict-extraction flag of the supervisor's own.** That extraction is keyed to
diff-review's verdict fields, not to a unit's schema, so it cannot land one of these
replies.

## Untrusted mode

`run --untrusted` reviews a tree without running any of it. Each lane gives a `read_only`
command and no `write_capable` one, because every unit, verifiers and synthesizers
included, runs the read-only command. The command must be this shape, with the lane's own
model and limits beside it:

```json
"read_only": {
  "command": ["claude", "-p", "--output-format", "stream-json", "--verbose",
              "--model", "⟪model⟫", "--tools", "Read,Grep,Glob", "--strict-mcp-config",
              "--mcp-config", "/abs/path/empty-mcp.json", "--setting-sources=",
              "--settings", "/abs/path/hooks-off.json",
              "--add-dir", "⟪input⟫", "--add-dir", "⟪cwd⟫", "--", "⟪prompt⟫"],
  "permission": "reads and searches files; no shell, no connector, no settings file",
  "result_mode": "stream-transcript"
}
```

- `--tools` holds no tool that runs or writes anything. `--strict-mcp-config` with an
  empty `--mcp-config` drops the user's connectors, which `--tools` alone keeps.
  `--setting-sources=` loads no settings file: the tree's own runs hooks as shell
  commands, and the user's can hold a key helper and read grants. `--settings` turns off
  the hooks plugins define.
- The supervisor starts Claude in an empty directory, so a hook or key helper of the
  organization's managed settings, which nothing removes, finds no script by a relative
  path. The snapshot and the input are reachable only through the two `--add-dir`s, and
  the supervisor refuses any other grant.
- `empty-mcp.json` holds `{"mcpServers":{}}` and `hooks-off.json` holds
  `{"disableAllHooks":true}`, nothing else. A file named by absolute path works on every
  platform; the same JSON inline works where the argv is passed as a list, not where
  Windows PowerShell 5.1 or a `.cmd` shim re-parses its quotes. Through a `.cmd` shim the
  supervisor refuses any argument holding a character cmd.exe acts on, quotes included.
- `--mcp-config` takes several values, so `⟪prompt⟫` comes after `--`.
- The engine skips `git status` and records the tree's cleanliness as unknown, because
  `status` runs any clean filter the repository's config names.

The other lane may be a **confined Codex**, which gives the run a second model. Codex
reads through its shell, so the operating system holds it instead: a permission profile
lets it read the minimal system paths and its working directory, the snapshot or the
unit's copy, and nothing else, with no write and no network. On macOS the supervisor adds
`/tmp`, `/private/tmp`, `/var/tmp` and `/private/var/tmp` to the profile with access
`'none'` at launch, because Seatbelt otherwise lets the session read and write `/tmp` and
write `/var/tmp`. On every platform it also adds
`-c shell_environment_policy.inherit='core'`, so a command the session runs sees PATH, HOME
and the like but none of the caller's other variables, such as an API key or a token. The
command below is the same on every platform. On Linux it adds read on one more file,
Codex's own program, which the sandbox starts again inside the profile and which an nvm or
npm install puts under the home directory. The supervisor finds that file from the program
it launches; the adapter cannot name it, and nothing beside it is opened.

```json
"read_only": {
  "command": ["codex", "exec", "--json", "--ignore-user-config", "--ignore-rules",
              "-m", "⟪model⟫", "-c", "approval_policy='never'",
              "-c", "default_permissions='frozen'",
              "-c", "permissions.frozen.filesystem={':minimal'='read', '⟪cwd⟫'='read'}",
              "-c", "permissions.frozen.network.enabled=false",
              "-c", "web_search='disabled'",
              "--disable", "apps", "--disable", "plugins", "--disable", "remote_plugin",
              "--disable", "browser_use", "--disable", "browser_use_external",
              "--disable", "in_app_browser", "--disable", "computer_use",
              "--disable", "image_generation", "--disable", "tool_suggest",
              "--disable", "skill_mcp_dependency_install", "--disable", "hooks",
              "--disable", "view_image",
              "--output-schema", "⟪schema⟫", "--skip-git-repo-check", "-C", "⟪cwd⟫",
              "--", "⟪prompt⟫"],
  "permission": "reads only its working directory, system files and, on Linux, its own program, held there by Codex's sandbox",
  "result_mode": "stream-transcript"
}
```

- Never `--sandbox`, `-s` or `sandbox_mode`: each replaces the profile with the older
  sandbox, which reads the whole home directory. The supervisor refuses them, any second
  readable path, `:root`, `~`, network on, a missing feature switch, and every flag or
  setting it does not know.
- Single-quoted TOML passes a Windows `.cmd` shim; double quotes do not.
- The payload sits outside the one directory the session may read, so the driver hands
  it over on stdin and fills `⟪prompt⟫` with a line that says so.
- Before planning, the driver asks Codex's own sandbox to read a file inside a granted
  directory, and to fail to read one beside it, read a file of the user's in `/tmp`,
  write there or beside it, or connect. The check may read its own interpreter's
  installation, which can sit under the home directory, and nothing else besides. Where
  any of that fails, the run stops before planning and says why. With
  `--accept-one-model`, on this command and every resume, the lane runs the Claude lane's
  command instead, the preview ends by saying so, and `dispatch.json` and the report
  record it. The check fails without bubblewrap or user
  namespaces on Linux, on Windows always (Codex there cannot hold reads to one
  directory), and on macOS when the run directory lies under one of the denied folders.
  It also fails on Linux where Codex sits under the home directory behind a wrapper the
  supervisor does not follow, such as a version manager's shim: the message then gives
  the absolute path to put in place of `codex` in the lane's command.
  With no Claude lane, the run stops. Never an unconfined Codex.

The supervisor holds every launch to one of those shapes, smokes included, and the driver
asks it about each lane's command before planning, so a wrong one costs nothing. `writers`
defaults to every slot of both lanes, since nothing is built. A run planned with the flag
keeps it: a resume without it is refused, and so is `--untrusted` on a run planned
without it. So is a resume whose confinement check answers differently from the plan's,
since a lane cannot change its model half way. Two Claude lanes are not two models unless
their `model` values differ, and the rung says which.

## When a run stops

`review_panel_run.py status <rundir>` prints what the run directory says, writes nothing,
and takes no lock — so it answers while a run is going, which is when an operator wants it.
Its token totals cover every unit's ended attempts, failed and retried ones included, and
say how many reported nothing. They leave out the launch checks before a run and any attempt
a stage's `--redo` discarded. If no ended attempt recorded a count, `status` says so.

An attempt whose outcome **cannot be proven** — no complete status record past its own
deadline and grace, or a claim with no spawn record — quarantines its unit. It is never
re-spawned and never landed, and the run stops and names it, because the worker may still
be alive and writing.

```
review_panel_run.py resolve-attempt <rundir> <unit> <attempt> --retry|--fail \
    --reason "…" [--stopped-confirmed]
review_panel_run.py resolve-unit <rundir> <unit> --grant-launches <n>|--fail --reason "…" \
    [--stopped-confirmed]
```

- Both **require `--stopped-confirmed`**, your attestation that the old supervisor and its
  worker are gone. The driver cannot establish it: the supervisor detaches its worker and
  says so. Without the attestation either command refuses — `--retry` because a second
  worker would start beside a live one, `--fail` because the attempt's capacity
  reservation would stay held until a completion the worker may never write, which at one
  slot per lane can stop the lane for the rest of the run. With it, `--fail` publishes the unit's error, releases the reservation,
  and that attempt's working copy becomes deletable.
- `resolve-unit --fail` asks for the same attestation while the unit has an attempt nobody
  can account for, and with it fails that attempt too, each with its own record. The
  reservation belongs to the attempt, not the unit, so failing the unit alone would release
  nothing and hold its slot until that attempt's worker completes, which may be never. At the launch ceiling, where every
  attempt is adjudicated, it asks for nothing.
- `resolve-unit --grant-launches` is the way out of the launch-limit quarantine, which a
  unit reaches when repeated infrastructure faults — not its own answers — used up its
  launches. The grant is itself a durable record, so replaying the run reaches the same
  ceiling every time.
- Every resolution is written once and takes precedence over a status arriving later, which
  is recorded as superseded. Nothing ever fabricates a supervisor status. The one record the
  driver writes itself is for a supervisor it started and saw exit without one: marked as
  the driver's, carrying the exit code and the end of stderr, written only over an empty
  file, and adjudicated as infrastructure that stops the run.

A **paused** run is not a quarantined unit and needs no resolution: a storage fault, a host
refusal or a provider outage stops the run having adjudicated nothing. Free the space,
restore the permission, restart the provider, and run the same command again. A paused
provider's message quotes the end of the latest failing attempt's `display.log`, which is
where a runtime that would not start says why; a lane's commands may be corrected before
the same command is run again.

Before its first unit, every `--go`, a resume included, smoke-tests each lane and mode, and
`resynthesize` those it can launch: the worker reads a string the driver wrote under
`⟪input⟫` and ends its reply with it, and a write-capable worker also writes it into an
empty `⟪cwd⟫`. A command that fails pauses the run with nothing charged, quoting the end of
its reply, or of its `display.log` where it never replied, under `dispatch/smoke/`. A provider refusal pauses the account and holds only that lane's
units; the other lane's go on. Past the
smoke, a lane and mode that has had no answer accepted and ends two attempts without a
closing object pauses the run the same way: those attempts charge nothing, and a restart
gives the corrected command a fresh count.

One ending is neither, and it names a lane: *lane B landed no unit*. That lane answered
none of the units it was given, so nothing it was asked to read reached the run and every
candidate addressed to it is unresolved — no report could say a finding was checked by a
unit that did not raise it. The driver stops at the first round boundary where nothing is
left that could change it, so the rounds that could not have rescued it are not spawned. It
is not resumable: those units are already answered by an error. Read `dispatch/<unit>/` for
what each attempt did, put that right, and plan a new run.

A run whose **synthesis** fell short — a batch that never came back, which the report's
appendix says — keeps everything else it found. Write the synthesis again as a later
generation, without reviewing anything again:

```
review_panel_run.py resynthesize <rundir> --adapter <config> [--max-hours <h>]
```

- It takes a run at `reported`, a v2026.10.0 run directory included, and leaves the marker
  there, so `run` on the directory still finds it finished. It takes the same supervisor
  options as a run.
- It writes `limits.json` from the adapter config before planning, so lower synthesis
  limits there plan smaller batches. The adapter may differ from the run's; the report
  credits the write-ups to the lanes they ran on and every other stage to the run's.
- The generation has its own budget (`budget-g<n>.json`) and its own pin
  (`adapter-pin-g<n>.json`); a stale drain request is cleared at start, as for a run.
- Run it again on a generation it left unpublished — drained, out of budget, killed — and it
  carries that generation on, keeping every landed unit; with a different adapter it is
  refused, naming the pin. `status` shows the published generation and the one being built.
