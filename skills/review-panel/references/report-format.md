# The report

`report` is the last stage and the only one that reads the dispatcher's record. **It** is
what writes `findings.json`, from everything the stages before it left in the run directory
— one record per candidate, one per site (a cluster: the reports of one mistake at one
place), one per defect (one mistake, with the sites where it has to be fixed), one per area
clustering touched, and the merge, merge check and synthesis rounds' own records where those
rounds ran — renders `report.md` from that structure, and converts that file into `report.html`. The page is the prose in
another format, not a second report written beside it: nothing decides what the page says
except what the report already said, so the two cannot disagree about a **fact**. The page
carries one thing the prose does not — a contents list — and that is navigation rather than
a fact, added by the conversion the way ids and back-links already are. Beside them it
writes the **fix brief** — `fix-brief.md`, the same records as `fix-brief.json`, and one
`fix-brief/D<n>.md` for each defect not refuted and each test to write — which keeps only
what an agent needs to fix each one and leaves out every refuted site. It does not carry the
operator's notes: a site the operator marked as mistaken is in the fix brief as the run left
it. A run reported before the fix brief existed gets one from `--rerender`. All of it lands
in the run directory, from what is
already there: `job.json`, `job-notes.json` where the interview left one,
`report-notes.json` where the operator wrote one, `inventory.json`, `areas.json`,
`units.json`, `candidates.json`, every verification, clustering, merge, merge check and
synthesis unit's `result.json` or `error.txt`, `dispatch.json`, and `snapshot/`, which is where the source
quoted at each established site is read from. Nothing else: no clock, no absolute
path, so two runs over one tree write byte-identical files whatever order their units landed
in.

The synthesis round is **optional**, and `report` is where that shows: the document is
always grouped by where each defect is placed, and a round that came back with a usable answer adds its tiers as
a level inside those sections. The round is written in batches, each naming its own tiers,
and a later round reconciles the names into one list; until it has, or where it did not
complete, each defect stays under its own batch's name, a name two batches spelled alike is
one section, and a line at the top says the names were not reconciled. The tier summaries
and the overview come last: the report prints the overview, `findings.json` keeps the tier
summaries, and the appendix names any summary or overview unit that did not come back and
any tier the limits were too small to summarize. A batch adds no tiers unless a usable
result landed, and the appendix names each batch that did not and says what its defects'
grouping is instead, while the batches beside it stand. A unit with neither a result nor an error beside it is recorded as
**missing** — nobody dispatched it, or something stopped its worker before it wrote
anything, which from the run directory look the same — and one whose worker wrote an error is recorded as **failed**, with the
diagnostic it left; the report says which, because "nobody ran it" and "it ran and broke"
are different things to know about a round. There is no synthesis record where no unit was
written: a run where `synthesize` was never invoked, and equally one where it ran over a
tree with nothing to write up. The round is handed only defects with a site that stood or
stayed open; a defect refuted at every site and a coverage gap need no heading, fix or
tier, and render as they would with no round.
The round itself writes only its units, its round records and the listing beside them; its answer reaches
`findings.json` because **`report` reads the result and records it there**, which is why the
document is a pure function of the run directory and not of anything the round did while it
ran — one answer, one reader.

It runs once. Any of its outputs already present is a refusal, because somebody may have
annotated what the first run wrote; `--rerender` is how you say you meant it, and it
replaces only its own outputs — every file in `fix-brief/` included, so none is left
from an earlier grouping — and refuses anything else in their way. They publish together —
a failure puts back the state the call found. The exit code says whether
execution completed — `0` for the documents written, `2` for a refusal — and never whether
the tree is clean.

The engine is the authority on the shape of its own output. What a status means, how a
verdict becomes one, what each section holds and what the stage refuses are all stated
where they are enforced, in the engine and in the schemas the payloads carry. What is
written down here is the one file the engine cannot produce and the one instruction it
cannot carry out.

## What the document holds

It opens by saying what the two numbers are — a **defect** (`D1`, …) is one mistake, a
**site** (`S1`, …) one place where it has to be fixed — and counts both: defects by
placement, sites by outcome, and the candidates behind them. A defect is placed under
Established when any of its sites is, under Refuted only when all are, and under Unresolved
otherwise; every site keeps its own outcome. Coverage gaps are counted by site, as the
coverage sections list them. Where the grouping or the narrative falls short of a finished
run — no merge yet, a merge or check reply not used, a synthesis that failed or refused an
entry, a run directory written before sites — a line at the top says which. The limits of
the run follow, then the operator's notes, then the two indices: every defect not refuted,
ranked by worst severity, then cheapest fix, then fewest sites, and every file with its sites
and their defects. Refuted defects are under **Refuted**.

Then the defects, under **Established defects**, **Unresolved** and **Refuted**, each by tier.
A defect of one site is one compact entry: its heading, one line naming the site, its
account, fix and related defects, its first test, what would settle it where it is
unresolved, and its quoted source. A defect of several sites gives its account once, a
table with one row per site (outcome, severity, what is particular to it, its test), and
the quoted source at each site, or why none is quoted. Without a synthesis account, a
defect of several sites shows the mechanism the merge check upheld. In a run whose job set
`grouping: "code"`, a defect whose site overlaps another defect's lines in the same file
names that defect under **May be the same defect as**: the engine
kept them apart rather than risk merging two defects into one.

**Evidence** follows, one entry per site in site order, headed by its number, location,
outcome and defect. It holds every line the site's readers and checkers recorded, less
exactly these: the defect's
account; the line giving the full path and the commit, stated once at the top; the quoted
source, the first test and what is not settled, which the defect entry shows; a clustering
note on a site the merge put in a defect of several, moved to the appendix; and a block
another site already printed, replaced by a pointer to that site. The appendix lists each,
with the mechanism every defect of several sites was merged on, the sites the check took
out, the compound sites and their second claims, and the record of the run.

## Test patches

With `test_patches` on, each defect in the fix brief carries `test`: one test a verifier
wrote for it, written as `fix-brief/D<n>.patch` beside `D<n>.md`. Where several members
have one, `red` comes before written-not-run, then a new file before an edit, then the most
severe site, then the lowest candidate id. Its label names both, as in `red, new test file`
or `written, not run, edits an existing file`; only a test the review ran red is called red.
A defect the run asked a test of and that has none says why, in `no_test`. The patch's paths
start at the root's place in its repository, so apply it from the repository top with
`git apply "<this run>/fix-brief/D<n>.patch"`, `<this run>` being the folder holding
`report.md`, then check the files it names exist: given
paths it cannot place, `git apply` writes nothing, says nothing and exits 0. Run the test from
`run_from`, also relative to the top, where its `argv` names files; an `argv` that named the
review's own copy of the tree in a way no such path stands for is null, and no command is
printed. The report gives each such defect one line naming the patch and its label, and where any defect has a patch its description says once how many,
how to apply one, and how to adopt them: each alongside its fix, or all at once marked as
expected failures. Where two published patches create or edit one file, the second will not
apply after the first: each such `test` carries `shares_files`, the other defects and the
files, its `D<n>.md` says to merge that file by hand, and the description names the
patches. A run with the switch off writes none of this.

## A later synthesis generation

A reported run synthesized again is published as generation n. Its stamp is
`{"generated": <original clock>, "generation": n, "resynthesized": <clock>}`, and the
subtitle says `Generated <original> · Resynthesized <clock>`; generation 1 keeps the
`{"generated"}` stamp, so an old report re-renders unchanged. `findings.json`'s `synthesis`
record is that generation's, and carries `dispatch`: the lanes `dispatch-g<n>.json` records
for it, which **How this ran** lists beside the run's own. That file is
`{"generation": n, "lanes": {...}}`, lanes as in `dispatch.json` but naming only those the
generation ran on, every lane a unit of it came back from included; it states no rung.

## `dispatch.json`

The engine never spawns, so it cannot know which adapter ran a lane or under what
permission. The driver writes that down, once, in the run directory, from what the run
actually did, and `report` states it and nothing stronger. One JSON object, parsed by name like the job — an
unknown key, a missing field, an empty value or a string the report could not write in UTF-8
is refused by name, and nothing is defaulted:

```json
{
  "rung": "two-runtimes",
  "lanes": {
    "A": {"adapter": "fresh sub-agents of the driving runtime", "permission": "read-only",
          "model": "model-a-v1"},
    "B": {"adapter": "the other runtime's command line under the read-only supervisor",
          "permission": "read-only sandbox to read; verification in a disposable copy with write",
          "model": "model-b-v1"}
  }
}
```

- `rung` is `two-runtimes`, `one-runtime-two-models`, `two-runtimes-one-model` or
  `one-runtime` — the four rungs the skill declares, and which one a record names follows
  the configuration the run was planned against, which is pinned and cannot change under it. There is no fifth: a run where one
  context was both finder and verifier satisfies none of what a status on the page means,
  and the driver refuses such a run rather than recording a weaker rung for it.
- `lanes` has exactly `A` and `B`; each records `adapter` (the runtime and the mechanism
  that ran the lane's units, in the dispatcher's words) and `permission` (the containment
  it actually applied). Both are free text on purpose: the engine cannot verify a sandbox,
  so it renders the claim verbatim rather than a vocabulary it could not check. Each may
  also record `model`, which `one-runtime-two-models` and `two-runtimes-one-model` require
  and the other two do not, so a run directory written before the field existed still
  re-renders.
- Cross-checks tie the rung to the lanes, comparing models by name as written:
  `two-runtimes` claims two runtimes and two models, so both lanes naming one adapter, or
  one model, is refused; `one-runtime-two-models` is refused where both lanes record one
  model; and `two-runtimes-one-model` is refused where the adapters match or the models
  differ. `one-runtime` is checked no further, and a record
  naming it with two adapters is accepted: the engine renders what it is given and cannot
  know what ran. The report then claims only what that rung allows.
- `writers`, optional, is how many write-capable units the driver let run at once across
  both lanes: a whole number of at least 1, from the driver that wrote the record, which is
  the one that finished the run. **How this ran** prints it beside the permissions, because
  more than one is the operator's claim; a record without it prints no line.

## The job, in the appendix

**The job** is an appendix subsection: one line per field, then **the job itself as JSON**, then
the commands that run it again. So a reader who did not write the job can tell how the tree was
divided, what each reader read for and what was in scope — and can re-run the audit from the
document, on the same tree and with an adapter configuration of their own. Those are the two
things the block says outright that it cannot supply, along with a fresh run directory; the
sentence to keep honest is that one, not a claim of reproducibility from the page alone.

Printing the JSON is the point: the report is what gets sent on, and an instruction naming
`job.json` names a file that is not traveling with it. `root` is the one field substituted, by
the literal `/absolute/path/to/the/tree`, which keeps the page down to a single absolute path.
Note that this is a well-formed absolute path: a job pasted back unedited is *accepted* and then
fails on the missing tree, rather than being refused on the field — one clause of warning is
cheaper than the confusion.

It sits in the appendix rather than beside the problem statement, and the paragraph under the
statement is what keeps that a move rather than a burial. **What that paragraph must go on saying
is in `DECISIONS.md`**, under *The job is in the appendix, not beside the problem statement* —
kept in one place because a shortened pointer that satisfies a partial list here is exactly the
regression that entry exists to refuse.

Every line is rendered from `job.json`, `job-notes.json`, `areas.json` and `inventory.json` and
from nothing a unit wrote, which is what stops it disagreeing with what ran.

**The printed JSON keeps its own spelling of every path.** It is one of two places that do; the
other is a sentence quoted from a worker, and the reason is the same — the one-spelling rule
governs what the renderer *composes*, and shortening a path in a reproduced record would be
editing it. A short name also names nothing outside this document, and the `files` list is what
tells a run which files to read. The path legend states both exemptions where a reader meets them.

## `job-notes.json`

The job file cannot say **where its own values came from**: the engine refuses an unknown key,
and the file is a statement of what ran rather than of how it was decided. So the interview
writes `job-notes.json` beside it, mapping a job field to `stated`, `defaulted` or `interview`.
**`job.md` is the contract** — it is written there, by the interview, and giving its shape twice
is how the two spellings drift apart. What is here is only what the *report* does with it.

Only `defaulted` puts a mark on a field's line — `(default)`. Marking the two that somebody chose
would put a parenthesis on nearly every line to say "as asked". But **the file's mere presence
changes two sentences**, whatever its values: with it, the report says an interview settled these
fields and that the section marks the defaults; without it, that nothing in the run directory
records which. So a notes file recording only `stated` values still earns its place — it renders
no mark and makes a true statement the report could not otherwise make.

**Absent is the ordinary case**, and it means only that nothing recorded the choices — a job
handed in ready-made has no notes, and neither has one written before the file existed. The block
says that rather than concluding which, because the absence cannot tell them apart. A notes file
that is *present and malformed* is refused instead of ignored: dropped, the report would say no
record of the choices is here, which is false while one sits in the directory unread. An unknown
field name or an unknown value is refused by name.

The driver copies it **after** `plan`, never before. `plan` refuses a run directory holding
anything but the job being loaded, and widening that guard to admit this file would admit every
other one too.

## `report-notes.json`

What you, the operator, know after reading the report has nowhere else to go: the answer to a
question the owner asked, a finding you can show is wrong, a caveat about the whole run. Said in
the conversation, it is lost when the conversation ends. It goes in `report-notes.json` in the
run directory, and `report --rerender` puts it in the report.

```json
{
  "answers": [
    {"question": "Is the loader safe to call twice?",
     "answer": "No. D4 and D9 are the two ways a second call breaks it.",
     "defects": ["D4", "D9"]}
  ],
  "corrections": [
    {"target": "D12", "reason": "The loop exits at x.py:40 before the index is used."},
    {"target": "build", "reason": "It failed only because the check had no network."}
  ],
  "caveats": ["The tree was read at a commit two weeks behind main."]
}
```

- `answers`: a `question` and an `answer`, both non-empty, and optionally `defects`, the ids
  the answer rests on.
- `corrections`: a `target` and a `reason`. The target is a defect id, or `build` or `tests`
  for the build check's two answers. One correction per target.
- `caveats`: sentences about the run as a whole.

Every key is optional, but the file has to record something. An unknown key, a missing field,
empty text, an id no defect in `findings.json` carries, and a second correction for one target
are refused by name, and nothing is published.

The report gives the notes a section of their own, directly after the description, labeled as
your reading: nothing in it was checked except the defects it cites. Each corrected defect, and
the build check line where that is corrected, carries a mark pointing at the correction. **No
count changes.** The counts are the panel's own, and a correction that moved them would
leave two runs' counts incomparable; the corrected ids are named beside them instead.
`findings.json` does not carry the notes, and no finding is edited.

The engine only reads this file, and `--rerender` never replaces it. A correction names a
defect by id, and ids come from the grouping the merge check accepted: after a redo, check each
id still names the defect you meant before re-rendering.

## Handing the report to the owner

Read `report.md` against the job. Then, before saying anything to the owner:

1. Answer every question the owner asked — the job's `questions`, and any asked since —
   citing the defects each answer rests on.
   Record a correction for every finding or build check answer you can show is wrong, with the
   reason, and a caveat for anything the owner should know about the run as a whole. All of it
   goes in `report-notes.json`, not in the conversation. With none of the three, write no file.
2. Run `<python> <this skill's dir>/review_panel.py report <rundir> --rerender`.
3. Point the owner at both outputs by path, with a line or two: `report.md`, for a person to
   read and audit — the rung, the counts by status, and what the notes answer or correct —
   and `fix-brief.md`, for an agent to fix from — the whole brief to one agent, or one
   `fix-brief/D<n>.md` per agent, on the tree the review read: the commit the brief names,
   plus any uncommitted changes the review saw. Say which
   defects your notes correct, since the brief does not carry them. Never inline a snapshot
   file, an evidence block or a payload: the report is the record, and what you say is the
   pointer to it.
