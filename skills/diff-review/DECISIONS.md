# diff-review — decisions

One rule in the supervisor throws away work on purpose, which is the kind of thing a reader
proposes softening without knowing what it is protecting. Nothing here runs: the review works
from `SKILL.md`, `review_runner.py` and the schema. This is for whoever wants to change that
rule.

## A failed terminal event discards the review, complete or not

**Proposed.** When the reviewer's final event reports failure, the supervisor reports the
whole run as an error and writes no findings — even where the reviewer had already produced a
complete review and the failure arrived afterwards. A review that finished should not be lost
to something that happened after it finished.

**Declined.** The supervisor cannot tell those two cases apart. A review cut off halfway and a
review that finished and then hit a failure produce the same thing on the wire: some
assistant text, then a terminal event saying it went wrong. Nothing in the stream marks the
review as complete — completeness is a judgment about content, and the supervisor
deliberately makes no judgments about content. Keeping the text whenever it *looks* finished
means sometimes reporting a truncated review as a clean one, which is the single trade this
skill says never to make. Discarding is the conservative direction: it costs a re-run, where
the other error costs a defect shipped on the strength of a review that never happened.

Worth knowing, for anyone reading the code to fix this: the failure almost never arrives the
way the proposal assumes. The terminal event typically reports success in its type field and
carries the failure in a separate error flag — a usage limit, an interrupted session — so a
fix written against the type field alone would change nothing that happens in practice.

**The text is not lost, though.** Discarding the verdict need not take the reviewer's words
with it. A failed transcript-mode run writes what the reviewer had produced to
the findings path plus `.partial` — or the next free name after it, since the path is claimed
and never overwritten, so an earlier failure's transcript survives a later one — and names the
path it actually used in the status line under its own key, while
`findings` stays null. So the conservative answer is unchanged — nothing is accepted as clean,
and the exit status is what it was — and a person can still read what the reviewer managed
before it stopped. The separate name is the point: `--findings` means a review completed, and
a caller that tests for that file rather than reading the status must not be able to find a
truncated review there.

**What would change the rest of it.** A way to know a review is complete without reading it —
a runtime that reports how its turn ended, or a structured result the reviewer fills in only
when it is done. Then "complete, then failed" stops being a guess, and the supervisor can keep
a finished review instead of preserving it under a name that warns you about it.

## Untrusted mode is enforced by the supervisor, not by the skill text

**Proposed.** `--untrusted` is a property of the launch line, so state the line in
`SKILL.md` and leave `review_runner.py` alone, so that the supervisor does not have to know
any one product's flags.

**Declined.** A launch line in prose is followed by a model, and the failure it prevents is
silent: a reviewer started with one flag missing reads the diff exactly as well, and runs
the tree's hooks or keeps a connector that can reach a database. The supervisor is the one
place every skill's launch passes through, so `--untrusted` there refuses, before launch,
any argv that is not Claude with the three read tools, the empty server list, no
settings file, every hook off and the prompt after `--`, or the confined Codex below. A
skill that gets the line wrong gets a refusal, not a weaker review. The check names
products because each guarantee belongs to one product's own controls.

**What would change it.** A CLI whose read-only shape cannot be told from its argv. The
supervisor could not judge it, so it would not be admitted.

## Untrusted mode admits a confined Codex as the different-model reviewer

**Proposed.** Keep the untrusted reviewer Claude alone, so the check names one product's
shape and nothing else.

**Declined.** A Claude author reviewed by Claude is same-model, which is the
rung this skill exists to avoid. Codex has no tool list that reads without a shell, but a
permission profile holds that shell to reading one directory, with no write and no
network, and the operating system enforces it. So `--untrusted` admits a second shape:
`codex exec` with the user's config and rules ignored, approvals never, a profile granting
`:minimal` and one absolute directory read, network and web search off, and each feature
that reaches past the sandbox switched off by name. The directory must be `--cwd`. It
refuses `--sandbox`, `-s` and `sandbox_mode`, each of which replaces the profile with the
older sandbox that reads the home directory, and `--trust`, which loads the tree's own
config and its MCP servers, which start outside the sandbox. The diff reaches the
reviewer through `--stdin-file`, since it sits outside the one directory the reviewer may
read. Where the confinement cannot start, Codex refuses the session, and the skill uses
the read-only Claude and reports same-model. That is every Windows run: Codex there
refuses a profile that restricts reads unless its elevated sandbox runs, and the elevated
sandbox refuses any profile that does not read the whole disk. On macOS the supervisor
adds `/tmp`, `/private/tmp`, `/var/tmp` and `/private/var/tmp` with access `'none'` at
launch, because Seatbelt otherwise lets the session read and write `/tmp` and write
`/var/tmp`, and it refuses a reviewed directory under one of them, which the entry would
hide. On every platform it adds `shell_environment_policy.inherit='core'`, because a
command the reviewer runs otherwise sees the caller's whole environment, secrets included,
and could copy one into the findings. On Linux it grants read on Codex's own program file,
because the sandbox starts that program again inside the profile, and an install under the
home directory is hidden there. It grants the file and not its package folder, since the
file is enough and a folder would have to be proved to hold nothing else. It finds the file
from the program it launches, so a second path in the caller's command is still refused.

**What would change it.** A Codex release that drops permission profiles or adds a way
out the switches do not close. Either is a change to the allow-list, not to the skill.

## An untrusted Claude loads no settings file and starts in an empty directory

**Proposed.** Load the user's own settings (`--setting-sources user`) and turn their hooks
off with `{"disableAllHooks":true}`. They are the operator's settings, and the switch
stops every hook in them.

**Declined.** Three things in user settings act without a hook. `apiKeyHelper` runs a
shell command to sign in, and a relative path in it resolves in the working directory.
`permissions.additionalDirectories` and Read allow rules let the session read outside the
tree. Under `user`, a helper such as `sh ./scripts/token.sh` runs the tree's script, and
the session can read and print a file from a granted directory. With `--setting-sources=`
the session still signs in, runs neither the helper nor a user SessionStart hook, and reads
the tree and nothing else. So the supervisor requires no source, spelled `--setting-sources=`
or `--setting-sources ""`. The skills show the first, because an empty argument does not
survive Windows PowerShell 5.1 or a `.cmd` shim. A provider set only in the user's
settings `env` is not loaded either; put it in the environment or a backend.

Managed settings cannot be dropped from the command line, and `disableAllHooks` given
there does not turn off a managed hook or the hooks of a force-enabled managed plugin. A
managed hook or helper with an absolute path runs the organization's own program, not the
reviewed code. One with a relative path resolves in the working directory, so the
supervisor starts Claude in an empty directory it makes and removes afterward, and
refuses `--cwd` for Claude. A relative path resolved from that empty directory names no
file, so a managed hook or helper given one runs nothing from the tree. A read grant in
managed settings still applies. It is the organization's own policy, and the supervisor
does not try to detect it: managed settings also arrive from the organization's server and
from device-management profiles, which no file check sees, and a check of some sources
would claim a boundary it cannot keep.

The tree reaches the session only through `--add-dir`, and that is an allow-list. Each
grant must be a directory the caller named with `--untrusted-read`, or one inside it:
absolute, with no parent-directory step, and neither a root, the home directory nor a
directory above it. On Windows the path names its drive, since `\review` names a
directory on whatever drive Claude starts on. Whether one directory is inside another is
decided by file identity, not by name, because a volume's case rules are its own. Each
named directory must be granted. A symbolic link in the tree that points outside the
granted directories does not widen them: Claude refuses a read through such a link.

The hook switch is compared type for type. Claude takes only a boolean and drops a
setting of any other type, so `{"disableAllHooks":1}` turns nothing off, though Python's
`1 == True` would pass it.

**What would change it.** A Claude flag that also drops managed hooks and helpers. Then the
empty directory would guard nothing and could go.
