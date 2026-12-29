# review-panel — decisions

Every rule here refuses something a reader would expect to be allowed, or allows something a
reader would expect to be bounded, or names a property the skill does not have. None is an
oversight. Nothing in this file is read at run time — the engine, `SKILL.md` and the briefs
under `references/` are the whole runtime path — and it exists so that a change to one of
these rules starts from what the rule is actually for.

The number of rules is deliberately not stated. Nothing reads this file while the skill runs,
so no check would ever contradict a count written at the top, and a figure nothing can
contradict drifts silently from the list beneath it.

## A drive-shaped first component is refused on every host

**Proposed.** `a:b.txt` is an ordinary relative filename on Linux and macOS, so only Windows
should refuse it as a drive path. Refusing it everywhere means that name can be neither
excluded nor assigned to an area.

**Declined.** A job file is authored on one machine and run on another, and the rule that
makes that safe is that a path means the same thing wherever it is read. Refuse the shape only
where the host would misread it, and the same job file becomes valid on one platform and
invalid on another — which is exactly the failure the whole normalizer exists to prevent. The
refusal is also the conservative direction: it rejects a name, where the alternative silently
reinterprets one.

**What would change it.** Nothing about the host. A job format that could mark a path as
literal, so the drive test is answered by the file rather than guessed from the text, is the
only change that reaches this.

## A verification batch is split by file, and never by finding

**Proposed.** Keep a verification batch — one area, one finder, one question — whole
whatever its size, because the unit's job is to weigh one set of findings against each
other, and half the findings in each of two units answers a different question from the one
that was asked.

**Declined, by reading what the unit is asked.** Neither verification brief weighs one
finding against another. Each puts one question to each candidate — is it real, or does any
test in scope construct this input — and the engine takes exactly one verdict per candidate
and refuses a reply that answers for one it was not handed. A part of a batch therefore asks
of each candidate exactly what the whole batch would. And an unbounded batch grows with the
run until it is more than one worker can read, and a worker handed that returns nothing
usable.

So `route` packs a batch over its lane's verification limits into parts **by file**, in
folder order. A file's findings are never split, since every candidate cites exactly one
file; each part goes to the batch's lane, so a finding is still checked by the lane that did
not raise it, and `check_routing` refuses a unit addressed to a raiser. Every part of a
coverage batch is shown the whole batch's tests. A batch that fits keeps its id; a part
gains `-f<k>` before any `-coverage` suffix and records its question as `asks`, so no reader
has to infer it from the id. A file over its lane's hard ceiling on its own is listed and
never dispatched, and its findings are reported as not verified.

**What would change it.** A verification brief that asks a verifier to judge findings
together — duplicates, or one finding's verdict resting on another's. Then the item would
be that group, not the file, and splitting by file would change the question.

## Below the supported floor there is nowhere to put the message

**Proposed.** The prerequisites promise `Python 3.10+ required`. On Python 3.7 the engine
instead dies at a syntax error, so the promised message never reaches the person who needs it.

**Declined.** The engine's own version guard runs after the interpreter has read the file, and
the assignment expression that fails to parse is one of many constructs an interpreter that
old cannot handle. Reaching the guard first means shipping a separate launcher written in the
oldest syntax the pack might ever meet, maintained forever against a case that gets rarer
every year. The supported floor is documented where somebody looks before installing.

**What would change it.** Evidence that people actually arrive here on such an interpreter —
a supported runtime that bundles one, rather than a machine somebody could in principle be
using.

## A lens heading inside the problem statement is not rewritten

**Proposed.** The problem statement is copied into a payload verbatim, so one that contains
its own `## Lens` heading produces a payload with two of them. Only the brief's wording about
the last section tells the reader which is theirs.

**Declined.** Verbatim is the property that matters. A payload is built from exactly four
things — the brief, the problem statement as written, the area's file list, and the lens — and
a test reconstructs the bytes from those four inputs to prove nothing else got in. Rewriting a
heading inside the author's own text breaks that reconstruction and starts a category of edits
with no natural end. The ordering rule already resolves the ambiguity: the lens is last, and
the brief says so.

**What would change it.** A reader misattributing a lens in a real run. The fix then is a
delimiter the author cannot accidentally type, not an edit to their prose.

## Evidence is bounded where it is rendered, not where it is parsed

**Proposed.** The brief caps a verifier's evidence output at four kilobytes, but the parser
accepts any length and the cap is applied only when the report is written. A verifier that
ignores the cap is accepted.

**Declined.** The cap is a statement about the report, which is what a person reads, and it is
applied there — keeping the tail, which is the part that carries the failure. Refusing an
oversized result at the parse boundary throws away a verdict that is otherwise complete and
correct, because a field it barely uses came back long. Rejecting whole work over a formatting
overrun is the worse trade of the two.

**What would change it.** Oversized evidence causing harm before it is rendered — memory
pressure on a real run, say, or a verdict whose meaning depends on the part that gets cut. The
bound would then belong at the boundary, with the truncation note still explaining itself.

## A worker is not separated from its siblings, and cannot be made to be

**Proposed.** A payload contains no other unit's output, and a test proves it by
reconstructing the bytes from the payload's declared inputs. The run directory should hold
the same line: a worker reads its own payload, its own schema and the snapshot, and nothing a
sibling unit produced. Dispatch should enforce that, rather than the report claiming it.

**Declined — the boundary is not enforceable on any dispatch line here.** Each dispatch line
can read another unit's landed result from the working directory it is given. The read-only
sandbox allows it with no approval: that mode bounds what a worker may **write**, and says
nothing about what it may read. The command-line worker given an explicit list of
directories can read it too, although the file lies outside every directory it was handed —
that flag widens a working set rather than denying what is outside it. A fresh sub-agent of
the driving runtime can read it on its first tool call; a sub-agent inherits its parent's
file access, and there is no boundary between them to begin with. Planting a marker file in
one unit's result and asking each dispatch line for it shows all three.

Moving the bytes does not help. Holding each result outside the run directory until the round
closes relocates them, and a worker that can read the whole file system can read where they
were relocated to — along with the dispatch transcripts, the scratch the dispatcher works in,
and everything else on the host. A file-placement scheme buys an inconvenience and is reported
as a property, which is the worse of the two outcomes.

**What the run directory does guarantee, stated as narrowly as it is true.** `check_rundir`
refuses a run directory inside the audited root, inside any repository bare or not, or holding
anything but the job file it was handed — every other entry refused by name, and a symlink
refused whatever it resolves to. That is a guarantee about **where the directory sits and what
it contains**, and nothing more: what lies in the worker's own working directory is this run's
files, so the failure that destroys a run — unrelated material sitting where the report is
written and read as though it were part of the job — cannot happen by accident.

It is not a guarantee about what a worker can reach. Reads are unrestricted, as above, and
the run directory holds a copy of the job, which names the audited root: a worker
that wanted the real repository's refs could open them directly, and the same is true of
another run's artifacts anywhere on the host. Two things are open, then, and both are stated
rather than papered over: within one run a worker is not separated from its siblings, and
nothing outside the run directory is out of reach either.

**What would change it.** A worker sandbox that bounds reads as well as writes — a per-unit
mount or jail that makes the payload, the schema and the snapshot the only paths that exist.
Then the boundary is a property of the dispatch rather than of what a worker happens to look
at, and it can be tested the way payload blindness already is.

## A clustering unit cannot drop a candidate it judges spurious

**Proposed.** Of everything in the run, the unit that groups an area's candidates is the
best placed to spot a bad one: it has every candidate in front of it at once, each with the
rationale of the agent that checked it, and it can see where three of them are restatements
of one taste. Let it return the ids it judges to be noise and leave them out of the report,
which is shorter and easier to act on for it.

**Declined.** Grouping wrongly and judging wrongly leave different amounts behind, and only
one of them leaves nothing. Split what should have been merged and a reader sees one defect
written up twice, notices the repetition and moves on. Merge what should have been split and
one description stands where two were — worse, and the reason the brief spends most of its
length on identity — but both candidates are still in the run, in one site, each with its
own verdict beside it. Judge wrongly here and a finding a reader raised and a stranger
confirmed leaves the report with nothing to say that it was ever there — not a line, not a
count that fails to add up. Its result would still be on disk in the run directory, which is
not the same as being in the document somebody actually reads. The person reading the report
is the one deciding what to act on, and a finding they cannot see is a decision made for
them by an agent that was asked a different question. So every candidate the unit is handed
comes back in exactly one cluster, the engine proves that before it uses the answer, and an
answer that fails the proof costs the area its merging rather than its findings.

**What would change it.** A real report abandoned half-read because of what it repeats,
with a grouping that was demonstrably good — that would show the volume costing more than
the findings are worth, which nothing so far does. Even then the answer is an ordering
rather than a deletion: what the run thinks is noise sits at the end, where it is still
there to be counted and argued with.

## A defect is one mistake, and the site is where the evidence lives

**Proposed.** One mistake copied into several places shows up as several defects, each with
its own heading, account, fix and test, and a reader has to discover that they are one
problem. Cluster the whole run at once instead of each area on its own, or join any two
findings that look alike, and give the joined defect one status.

**Declined, in favor of two levels.** A **site** is what clustering produces: the reports of
one mistake at one place. It is still built per area, which is what bounds each clustering
payload, and a file belongs to one area, so a site never spans areas. A **defect** is one
mistake with one or more sites, and it may span areas. Everything a reader or a checker
established stays on the site — location, quoted source, evidence, verdicts, status,
corroboration, severity and the test that should fail first — computed from that site's own
candidates and copied, never re-derived from what a later round said. A defect's status is
a placement and nothing more: under Established if any site is, under Refuted only if all
are, otherwise Unresolved, always shown with the count at each outcome. One status for the
whole group would let an established site vouch for a refuted one.

**The grouping is a claim, so the other lane checks it.** No verifier ever said that two
sites are the same mistake: every verdict is about one site. One merge unit, on the first
lane, reads a compact record of every site and proposes groups, stating the shared mechanism
once and how each site instantiates it. A unit on the other lane then judges every site of
every group of two or more against that stated mechanism, site by site. Only the sites it
upholds stay; a group left with fewer than two dissolves; a site it says carries a second
claim leaves. The engine proves an exact partition of the sites, refuses a group mixing a
defect with a coverage gap, and refuses any defect of several sites that no accepted check
covers. A reply that fails a check is discarded whole, as a clustering reply is, and a check
that never lands accepts no group: either way every site that reply covered becomes its own
defect and the report says so. Where a round was batched, that is one batch's sites; the
other batches' groups stand. Sites are grouped only as the unit grouped them, never by a chain of
pairwise likeness, because A resembling B and B resembling C is not one mistake.

**A compound site stays apart.** A finding carries its reader's report whole, and one that
asserts two mistakes makes a site asserting both. Folding it into the defect for one of
them hides the other under an account and a fix that do not mention it. So the merge names
such a site and keeps it in a group of its own, the engine refuses a reply that puts one in
a group of several, and the check's question about a hidden claim catches one the merge
missed.

**The reader's one-mistake rule is not enforced, and that is enough.** The reader brief says
each finding is one mistake and two problems at one place are two findings. Nothing checks
it. A reader that ignores it produces a compound site, and the two nets above keep that site
out of any group, so the cost is a mistake written up twice rather than a claim lost.
Enforcing the rule would mean splitting findings into single claims before verification,
which changes the reader's schema, routing and verification together.

**The merge round and the merge-check round both have ceilings, checked when they are planned, and they decide batching.**
The merge's input is batched to 4,000 lines and 400 KB (`MERGE_CEILING`), its reply to
64 KB estimated at 256 bytes a site; the check's input to 6,000 lines and 400 KB
(`MERGE_CHECK_CEILING`), its reply to 64 KB at 384 bytes a checked site. A single site or
group larger than a ceiling on its own still goes, in a batch of its own, and the reply
figure is an estimate the plan uses, not a size the engine measures. All of these are
batching estimates with headroom, not measured model limits. Over the merge's ceiling the
sites are split into batches by directory and merged within each,
and the report says merges across batches were not attempted: a large run loses the
cross-batch merges rather than all of them, which skipping the round would. The check
batches by group and never splits one, because half a group checked is a different claim.

A size cap on a defect is not among the guards. One mistake copied twelve times is one
defect of twelve sites, and a small group can be wrong; the check is what decides.

**What would change it.** Findings split into single claims before they are verified, which
would make every site assert one thing and retire the compound-site rule. And a real run
reaching either ceiling, which would give its value a measurement rather than a margin.

## The engine starts no worker, even with a driver beside it

**Proposed.** A Python program drives every round, so nothing is left that needs workers
kept out of the engine. Fold the driver's loop into it: one program, one place to look, and
no boundary to explain.

**Declined, and the boundary is narrower than it looks.** Three reasons commonly given for
it are not reasons, and saying so is most of what this entry is for.
Runtime neutrality does not require it — the adapter file supplies that, and the driver
names no product anywhere. Spawning nothing does not keep the engine small; it is the same
order of magnitude as the sibling that spawns, and today it is the larger of the two.
And dispatch inside the engine would not cost the report its determinism, because the report
is a pure function of run-directory data whatever started the workers.

What the boundary actually buys is testability, and it is worth the explanation. The engine
decides what a defect is, how files are divided and how a report renders, and **none of that
can start a process** — so the whole of it is provable without launching a model, which is
most of this skill's suite. Fold the two together and every one of those tests inherits
locks, provider outages and disk accounting. The second thing it buys is the resume: the
engine's stages are the units of work recorded on disk, and keeping *what a stage means*
apart from *how a worker is launched* is what makes a stage atomic enough to resume to.

They are not two processes. The driver imports the engine and calls its stages **in-process**
under the run lock it already holds — a subprocess would mean two programs writing one run
directory while the lock says one owns it. So the boundary costs a module import and an
explanation, and nothing at runtime.

**What would change it.** A stage that genuinely cannot be decided without knowing how its
workers were launched. Nothing has needed that yet, and the placement rule in
`references/architecture.md` exists to keep the next thing from needing it by accident.

## A synthesis unit cannot drop a defect it judges unimportant

**Proposed.** The round that assigns tiers sees each of its defects in full, with what each
is and what the check concluded. That is the vantage point from which a defect that is not worth a
reader's attention is obvious, and the round is already writing the order the reader works
in. Let it leave one out, or file it under a tier that means "ignore this", and the document
stops spending a heading on something nobody will act on.

**Declined.** The same rule as the clustering unit's, one stage later, and the argument is
the same argument with more to lose. A defect reaching this round has been raised by a
reader, PUT to a stranger that did not raise it, grouped into a site under a proof that no
candidate was dropped, and into a defect under a proof that no site was. Four stages have
been built to make sure a finding cannot quietly disappear. A fifth that could delete one
would undo all of it at the last step, and
at the step where the least evidence remains: the round is handed no status and no severity,
so the thing it would be deleting is a defect it cannot see the standing of. So each batch's
assignment is proved a partition of exactly the ids that batch was handed before it is
believed, and a batch that failed, never landed or returned a non-partition leaves its own
defects grouped by status rather than dropping what it could not place, while the batches
beside it stand. A tier the batch's own reply never declared costs that one defect its whole
assignment — the tier, the narrative, the fix and the references it named — because an
entry filed under a name its reply did not declare is one the engine cannot place among
that batch's tiers, not a good entry with one bad field. **The defect itself is untouched**:
it falls back to its status group carrying everything the earlier rounds established about
it, and the report names the refusal.

**What would change it.** Nothing about the volume, which is an ordering problem and has an
ordering answer: a tier the round declares LAST is still a tier, and a reader who stops
reading has still been shown what they stopped before. What would change it is a stage that
could establish a defect is not real. This round is not that stage — not because it cannot
open a file, since its brief gives it a disposable copy of the snapshot and tells it to read
what it needs, but because **nothing checks what it returns.** A verification is a claim one
agent makes and another settles; a synthesis is a claim nothing settles, which is why its
prose is marked as a reading. Letting it delete a defect would give the one unchecked stage
in the run the last word over three checked ones.

## The synthesis round is batched, and no payload carries the whole run

**Proposed.** Keep the round to one unit, handed every defect's material and the whole defect
index. One unit names one vocabulary for the run, so two phrasings of one theme cannot
appear, and any defect can be cited from anywhere. The payload grows linearly with the
defect count, and the index cannot crowd out the detail it sits beside.

**Declined, because linear growth is still growth past what a model reads in one piece.** A
run of a few hundred defects makes a synthesis payload near a megabyte, and a single unit
that returns nothing leaves the report with no write-up and no tier at all. One vocabulary is
worth nothing on a report that has none.

So the round is planned in batches, packed in folder order under the synthesis limits in
`limits.json` and alternating lanes. **Each batch names its own tiers**, in the project's
own terms, for the defects it holds; a later round reconciles the names across batches, and
until it has, two batches' identically spelled names are one section and differently spelled
ones are two. **Each batch's index holds only the outside defects that share a file with one
of its own** — the only outside defects a reference from it can survive to, since a reference
across batches is kept only on a shared file — capped at the synthesis index limit, and the
payload says how many the cap left out. A batch that fails costs its own defects their
write-ups and nothing else.

**The byte counts are deliberately not written here.** The brief is part of every payload, so
a figure for it goes stale the next time the brief is edited. Every unit records its own
`payload_bytes` and `payload_lines` in `units.json`, and the limits it was planned under, so
a real run states its own size without anyone measuring anything.

**What would change it.** A model that reliably reads and answers the whole run in one
payload, measured at the sizes real runs reach. Even then a batch costs only the round that
reconciles tier names, so the bar is the measurement, not the intuition that one unit is
simpler.

## A cross-reference is checked, and checking is not the same as being true

**Proposed.** The report drops a cross-reference whose id names no defect in this run, and
one whose two defects share no file. Having checked those, print the connection plainly: the
document already says these two defects are related.

**Declined — the check is narrower than the claim, and the report says so.** What the engine
can see for itself is that the id resolves and that the two defects touch a file in common or
were written up in one batch. A shared tier is not used for a synthesis this engine writes:
tiers are named per batch and reconciled only afterwards, and a shared heading says nothing
about two defects' code, while one batch writing up both means one unit read both and judged
them connected. A synthesis written by v2026.10.0, whose one unit named the run's one
vocabulary, is still checked by a file in common or one tier, so its report re-renders with
the references it had.
What the prose asserts is that the two are related **in the way it says** — the same
mechanism at two sites, one causing or masking the other, one fix that has to account for
both. Nothing in this run establishes that. Confirming it would need a stage that read both
defects and the code around them, which is a round of its own and does not exist. So a surviving
reference is **checked, not verified**, and the sentence at the top of the body that marks
the round's prose as one agent's reading covers the references too. A reference the check
refuses is dropped and named, so a reader can see what was refused rather than only what was
allowed.

**What would change it.** A round whose answer something else checks. This one can already
open both files — its brief gives it the snapshot and tells it to read what it needs — so
the gap is not access, it is that nothing settles what it concludes from them. Short of
that, the honest move is the one already made: check what is checkable, print what survives,
name what did not, and say plainly that the rest is a reading.

## A worker that outlives the run that started it is not collected

**Proposed.** Stopping a run should stop the workers it started. A sweep interrupted part-way
can leave agents reading, reproducing and spending quota against a run directory nobody is
waiting on.

**Declined.** Nothing in this skill can reach them. The engine starts no process but git, so
it has nothing to signal and no list of children to signal it with. A worker the harness
spawned belongs to the harness and is the harness's to end. A worker launched through the
supervising program is bounded by that program's deadline, which collects it eventually
rather than promptly — and only while that program is itself alive, which the rung decides:
where both lanes are contexts of the host, no supervisor is in the picture at all and no
deadline applies to either. And the instruction that would do the collecting would have to
run after the thing that would execute it has been stopped, which is the one moment no prose
in a skill file runs. Writing a clean-up step anyway would be a promise the run cannot keep,
and a promise that reads as a guarantee is worse than a stated limit: somebody would stop a
sweep believing it had been tidied up.

**What would change it.** An engine that starts the workers itself, which would give it
process handles and a place to put a signal handler — the entry above is where that question
lives, and this limit is one of the things that would be bought with it. Short of that, a
harness that exposed a cancellation the dispatching agent could register against, so the
stopping and the collecting happen in the layer that owns the processes.

## A coverage gap is not judged on the defect scale, and does not borrow its words

**Considered:** routing a coverage finding to the ordinary verifier, which already exists,
already knows the tree, and already answers in four statuses the report can render. One
brief, one schema, one ladder.

**Declined.** The two questions have different answers, and the verifier that asks *is this
failure real?* answers correctly about a missing test every time: it is not one. A gap
asserts nothing about the code being wrong — a branch can be perfectly correct today and
have nothing guarding it, which is usually why nobody noticed the test was absent. Run
through the defect brief, a gap is liable to come back `refuted`, and `refuted` is rendered
under a heading that tells the reader nothing beneath it is work, so real, named, missing
tests would be filed as dismissed claims. That is not a rendering problem: the defect
question is the wrong one to ask of a gap.

So the statuses are the gap's own — the branch exists and no test in scope builds the input,
or a named test does, or nothing could tell — and the engine refuses each set on the other's
batch rather than translating between them. A verdict that answered the wrong question did
not answer this one, and a translation layer would be the engine deciding what a worker
meant.

**What would change it.** A finding shape that carried its own question, so one brief could
branch on it without the router having to. That is a larger change than it sounds: the
shape is the reader schema, and every reader would then be writing a field only one unit
ever fills.

## An auditor is bounded by the area that owns the test, not by where the tests are read

**Considered:** giving the coverage round to every area whose payload can reach a test,
including one whose only test arrives through `also_read`. It is the same agent asking the
same question, and more areas asking it finds more gaps.

**Declined.** A gap would then be raised twice, from two directions, by two units that
cannot see each other — and clustering cannot make them one site, because a site never spans
areas. The merge round may put the two sites in one defect, since a defect can span areas,
but that is a claim it is free not to make and the other lane is free to refuse; left
apart, they are two entries for one missing test, in two sections, with nothing in the
report saying they are the same thing. Ownership is the rule that makes the round total without
making it overlap: the auditor sits where the tests are, and follows a test to a subject
another area owns through the `also_read` list its readers already carry.

**What would change it.** Sites that may span areas, which is a change to the closure
proof rather than to this round — every candidate belongs to exactly one area, and that is
what makes the batch key total. Defects spanning areas do not reach it: a defect joins
sites, it does not make two findings about one place into one.

## The file that would settle a claim is a field, not a sentence to be parsed

**Considered:** leaving the file inside the unresolved reason — the verifier names it in its
rationale — and having the report read those rationales to build the table of what one more
file would settle. No schema change, no new field, and the information is already written
down.

**Declined.** It is written down in prose, and a table built by pattern-matching prose is a
table that is confidently wrong: a class name is not a path, a sentence can name two files
or none, and a package is not a file. The table exists to be spent against — an owner
deciding whether to widen the next run's scope — and a wrong number there is worse than no
number, because no number invites reading the entries and a wrong one does not. Everywhere
else this engine refuses to infer what a worker meant; inferring it here would be the same
mistake with money attached.

**What would change it.** Nothing about parsing. A verdict that named the file some other
structured way — a reference to an inventory entry rather than a path — would change the
shape of the field and not the decision to have one.

## An abbreviated quotation is a quotation, and the ends are what is checked

**Considered:** requiring a reader to quote the whole of a cited range, which is what an
exact comparison demands, and dropping the schema's permission to abbreviate a long
one to its first and last lines.

**Declined.** A forty-line citation would then carry forty lines into a payload that is
already the largest thing a reader is handed, and the permission exists because of that. The
comparison follows the schema instead, and a warning raised on every abbreviated
quotation is a warning nobody acts on — which costs the ones that are real, since they sit
among them.

What is checked instead is what a range actually is: every quoted line appears in the range
in the order given, and the range's own first and last lines are among them. A quotation
that pins both ends has established the thing the check exists to establish. Leaving out
the middle is permitted; leaving out either end is not, and a one-line quotation of a
multi-line range fails because one line cannot be both ends.

**What would change it.** A reader that quoted by digest rather than by text, which would
make the check exact and the payload small at once — and would require the reader to compute
something rather than copy it, which is a different kind of instruction to obey.

## A `needs_files` entry holding a space is prose, even when it is a filename

**Considered:** admitting an entry with a space in it, since a real path may hold one, and
discriminating prose from a path some other way — by trying to open it, or by asking whether
it looks like a sentence.

**Declined.** Neither alternative is available where the check runs. Every path in this field
is by definition outside the reviewed set, so there is nothing to open it against; and a
description of a file is written in the same characters a file name is, which leaves no test
short of understanding the sentence. A space is the one signal that is cheap and almost always
right, and the angle brackets and quotes catch the same answer wearing punctuation.

The trade falls the safe way. A path this refuses costs one row in the table pricing what the
run left open. A sentence this admits costs the table its meaning: it cannot be opened, it
cannot be counted, and it sits beside real paths looking like one of them.

**What would change it.** A verifier that returned the file as a structured object rather than
a string, so that "this is a path" is something the reply states rather than something the
engine infers from the characters.

## A refused entry is silent unless it empties the list

**Proposed.** Report every refused entry to the dispatcher, so a verifier that answered one of
three in prose is told about it.

**Declined.** There is no channel for it that does not lie. The only per-verdict report the
engine carries is the rejection list, and both the report and `check` render an entry there as
a verdict that could not be read and cost its candidate — which would be false for a verdict
that was read perfectly and lost one row of a table. Adding a second channel means a second
thing every renderer has to know about, for an event that costs one row.

So a refused entry beside a path that stood is dropped silently, and one that empties the list
is named in full — in the refusal that was already going to fire, under the rule about a
verdict that needs a file outside the scope and names none. That is the case where the entry
actually cost something, and it is the case a dispatcher can act on.

**What would change it.** A per-verdict note channel distinct from rejection, which would earn
its place if anything else ever needed one.

## An unstated `run_kind` is refused with an executed one

**Proposed.** Treat evidence whose `run_kind` is absent as documentary on a
`confirmed_by_reading` verdict, since a verifier that ran the code would more likely say so.

**Declined.** The permission exists for one act — searching the tree to check a reading — and
that act is narrow enough to be named. Reading silence as the permissive answer would make the
rule enforce nothing: a verifier that ran the code under review and omitted the field lands the
strongest evidence it has under the weakest status, which is the error the rule is for.
Refusing costs a verdict and says exactly which field would have saved it.

**What would change it.** Making `run_kind` required on evidence, which would remove the
silence rather than interpret it — and would refuse every verdict written before the field
existed.

## A wrong quotation is not searched for elsewhere in the file

**Considered:** reporting the range the quotation *would* have matched, so a citation off by
twenty lines names its real location instead of only failing.

**Declined.** The comparison reads the cited slice and nothing else, and that bound is what
makes it cheap enough to run over every finding in a result at landing time. Searching a file
for a quotation is a different operation with a different cost, and it has no answer for the
common case — a quotation that matches nowhere, because it was reflowed rather than misplaced.

What is reported instead is where the two came apart: the position in the quotation, and the
line number in the file the range had reached. That distinguishes the two repairs a dispatcher
is choosing between, which is what the printout is for.

**What would change it.** A reader that cited by digest, the same change that reaches the
abbreviation rule above.
## A test's subject is derived, and the looser half of the derivation still runs

**Considered:** resolving a test to its subject by name alone, and using the text of the
test only where the name answers nothing.

**Declined.** A file name encodes one subject. A test exercising two classes can name one of
them in its own name, and a rule that stops as soon as it has an answer misses the second
every time — which is a source file audited by nobody, the failure this whole arrangement
exists to remove. So the mention pass runs BESIDE the name rule rather than after it, and
the two answers are unioned.

What that costs is the other direction, and it is real: a test names the classes it mocks
and imports as well as the one it exercises, so a source file can be linked to a test that
merely stands next to it. Two things hold it: every link carries which rule produced it, and
the plan preview prints the whole map before a single unit is dispatched. A person who knows
the code reading one line is the only thing that can tell a wrong guess from a right one, and
that is the moment to do it.

The weakness is sharpest where a file stem is an ordinary word — a `run.py` is linked by any
test whose text contains `run`. It is bounded by "mentioned in a test in scope", which is far
tighter than making every file in an area the auditor's business.

**What would change it.** A job that states the links, which is what subject mode already is.

## Subject mode derives nothing

**Proposed.** Derive test-to-subject links in both partition modes, so one rule decides where
an auditor goes however the areas were chosen.

**Declined.** In subject mode a person wrote the areas and wrote `also_read`, which is the
same statement — these tests belong with that code — made by somebody who knows the tree.
Deriving it again would silently overrule a deliberate choice with a guess, and the guess is
the thing with a known false-positive rate.

The rule that differs by mode is settled once, in `partition`, where the mode is known, and
carried on the area as `audited`. Every later caller asks the area rather than re-deriving
it, so the two rules cannot drift into three.

**What would change it.** A subject-mode job that asked for derivation explicitly, which is a
job-format change rather than a rule change.

## An auditor may file only in the files it was asked about

**Considered:** letting a coverage auditor locate a finding anywhere in the snapshot, as a
reader may.

**Declined.** It is what makes many-to-many safe. One test can be about two source files in
two areas, so the same test is listed for two auditors, and without this rule each could
raise the same gap against the other's file — two findings, from units that cannot see each
other, that no clustering round would know to merge.

A misplaced finding costs itself and the unit lands with the rest, by the same rule as a
location outside the snapshot. The auditor answered; one finding in the wrong file is not
grounds for discarding the others beside it.

**What would change it.** Nothing about the auditor. Sites never span areas, so no
clustering round merges the two; a defect can, but only as two sites of one mistake after
the other lane has checked it, which softens the duplication argument without removing it.
Sites that could span areas would remove it, and would still leave the bounding argument
standing.

## An untested file is not shown to the auditor at all

**Proposed.** List every file of the area, marking which have tests, so the auditor can see
what it is not being asked about.

**Declined.** That produces noise. An auditor that can see an untested file beside a tested
one writes "no test constructs this input" about it, which is true of every line of a file
nothing tests and is true because the file has no test rather than because of anything the
auditor read. One untested file can yield dozens of such findings, and a verifier then
confirms each with the same sentence.

What a run is missing tests for is a question the report already answers from the inventory,
where it costs no agent anything.

**What would change it.** Nothing. A file with no test in scope is not a coverage gap the
panel can characterize; it is a fact about the job's scope.

## The job block names the root as a field and not as a path

**Proposed.** "The job" states every other field of the job it renders. The root directory is
the one a reader most wants — which tree was this? — so spell it out there.

**Declined.** The page states exactly one absolute path, the run directory, so that a reader
holding the report weeks later has a way back to the payloads and the transcripts. Everything
else is relative to the reviewed root, and a second absolute path is what the check on that
invariant exists to catch: a report is read on somebody else's machine, where the operator's
filesystem is not information but exposure.

**The printed job is where this bites, and it is the only field substituted there.** That
block exists to be pasted back to a runtime, so every other field is verbatim; `root` renders as
a placeholder. The cost is real and small: one edit before the paste. It is also the field a
reader would most often have had to change anyway — the tree is on their disk, at their path,
and a job carrying somebody else's absolute root is a job that fails on the first run.

The commit and its date are not withheld by this: they are in the subtitle under the title,
and the whole sha is under "How this ran".

**What would change it.** A report meant to be read only where it was produced, which is the
opposite of what the page is for — or a decision that a pasteable job matters more than the
one-path property, which is the trade this entry is the record of. Nothing about the job format
reaches it.

## The job is in the appendix, not beside the problem statement

**Proposed.** The statement a reader acts on is quoted under the title. The rest of the job
decides what every coverage claim below it means, so put the whole of it there too, where
nobody can miss it.

**Declined.** The appendix is defined as the record of the run rather than the work it found,
and nothing in the job is needed to fix a defect — a subject-mode job runs to a screen of area
names, file counts and per-area lenses, which is a wall between the statement and the first
thing a reader came for. The path legend sits in the appendix for the same reason and by the
same rule.

What makes it a move and not a burial is the paragraph under the statement, and that paragraph
is the part to protect: it says the statement is one field of a job, names the section, says who
settled the other fields and when, and carries the shape of the run in one sentence. **That
sentence stays up front whatever else moves** — the summary counts areas, and whether an area is
a slice the engine cut or a subject somebody named is what those numbers mean, so a reader sent
to the appendix to find out is reading numbers they cannot interpret where they sit.

**What would change it.** A reader who cannot follow a pointer, which is a different document
from this one. Shortening the pointer to a bare "see the appendix" is what would undo it, and
that is the change to refuse.

## The snapshot holds the review and the lockfiles, and not the whole tree

**Proposed.** Copy every file git tracks into the snapshot, excluded or unlisted. The snapshot
is also the tree the probe and the verifiers build in, and a build needs the whole tree:
without the lockfile an install resolves newer versions than the repository pins, and every
build error and failing suite it reports is a fact about a tree nobody has; without the rest
of the project a build over a `files` list cannot run at all.

**Declined, except for lockfiles.** Any worker may open anything in the snapshot. An owner
excludes a file, or leaves it off a `files` list, as often to keep it from the models as to
spare the readers, and copying the whole tree would hand the same job more of the repository
than it chose, with nothing in the job saying so. So the snapshot holds the files under
review and, inside a repository, every lockfile git tracks: a lockfile names package versions
and where to fetch them, it is what an owner most often excludes because nobody wants it
read, and it is the one file an ordinary review is missing when its install goes wrong. The
run says before it starts how many lockfiles it copies beside the review.

What this costs is buildability where the review is small. A `files` job over a few files, or
a job that excludes code the build compiles against, gets a build that cannot run, and the
report says so rather than reporting a result for a tree it did not have. A finding a reader
locates in a file that is not in the snapshot names no file it could open and is rejected.

**What would change it.** An owner who wants the whole tree built and accepts that the models
may read all of it. That is an opt-in on the job, not the default.

**The opt-in, as built: `support`.** The job names exactly what else the snapshot carries —
a test directory, its helpers, a build file — so a verifier's test can run there. Support
files are copied beside the lockfiles, listed as support in `inventory.json`, read by no
reader, kept out of the tree digest, and refused as a finding's location; the run counts
them apart from the lockfiles before it starts. The job, not the engine, decides what the
models may read beyond the review, so the reason for declining the whole tree still holds.

## A correction sits beside a count and never changes it

**Proposed.** When the operator records in `report-notes.json` that an established defect is
wrong, move it: count it as refuted, or drop it from the ranked list. The operator has read
the code and the report together, and the report should say what is true.

**Declined.** The counts are the panel's result, and that is the one thing about them two
runs can be compared on. A count the operator can move measures the operator as well as the
panel, and nothing records which runs were corrected by how much. The operator's reading is
also the one thing in the report nothing checks: a verdict is a claim a second agent settled,
and a correction is one person's claim with a reason. So a correction is a mark on the entry,
a line beside the counts naming what was corrected, and a section labeled as the operator's
reading. The defect keeps its status, `findings.json` does not carry the notes, and the engine
never writes to the notes file.

**What would change it.** A correction that is itself checked — sent to a verifier the way a
finding is, and settled by one. That would be a verdict, and it would belong in the counts.

## A bad test costs the test, not the verdict

**Proposed.** Refuse a verdict whose `test` is malformed, the way a verdict that breaks its
own rules is refused: a red test with exit status 0, a written test with a path outside the
copy, or a red test whose output does not hold the text it said the failure prints. A
verifier that cannot report a test correctly may not have judged the claim correctly either.

**Declined.** The verdict and the test are separate acts. The judgment was made before the
test was written, the test is an optional field, and the default dispatch does not enforce
the reply schema, so a malformed one is ordinary. Refusing the verdict would turn an
established defect into `unresolved` over a field the run only asked for. So a test the
engine cannot accept is set aside with the reason, the verdict stands, and the record says
why no patch shipped. The same holds for a test the run did not ask for: with the switch
off, beside a verdict that is not established, or below the threshold. The engine checks
the message rather than trusting the label: a red test whose output lacks its
`expected_failure` is set aside, never relabeled, because an import error also exits
non-zero.

**What would change it.** Evidence that a malformed test predicts a wrong verdict — runs
where the verdicts beside set-aside tests are refuted on a second check more often than the
rest. Then the test would be evidence about the verdict, and belong in its rules.

## A run that asks for no test tells its verifiers nothing about one

**Proposed.** Keep the test-writing section in the verifier brief and the `test` property in
the verifier schema, so every defect payload carries both and a run with the switch off reads
past a section that opens by saying it does not apply. One brief, one schema, and a payload
whose size moves the way any brief edit moves it.

**Declined: off costs nothing and changes nothing.** The section and the property reach a
verifier only when the run asks for tests: `references/verifier-failing-test.md` follows the
brief and `verifier-failing-test-schema.json` joins the schema, in the payload and in the
unit's `schema.json` alike. A run with the switch off sends the base brief and schema alone,
so each defect payload is smaller by that section and that property, more candidates fit in a
batch, and no verifier is handed instructions for a field it must leave null.

**What would change it.** Tests asked for on most runs, such as a mode that is on by
default. The split would then save almost nothing, and one brief is simpler to keep true.

## A run that asks for no test asks its probe for no conventions

**Proposed.** Keep the conventions section in the probe brief and the `conventions` property
in the probe schema, and tell the probe in its payload to return an empty list when the run
asks for none. The schema stays one file and the probe always answers in one shape.

**Declined, on the rule the verifier entry above follows: off costs nothing and changes
nothing.** The request, the section and the property reach the probe only when the run asks
for tests: `references/probe-test-conventions.md` follows the brief, the payload's
`## Test conventions` line asks for the notes, and `probe-conventions-schema.json` joins the
schema, in the payload and in the unit's `schema.json` alike. A run with the switch off hands
the probe the base brief and schema alone, with no request for notes. A reply that sends
notes anyway still parses, and the notes reach no output.

**What would change it.** The same as for the verifier: tests asked for on most runs.

## The report is a record and plain functions, and the record stays in memory

**Proposed.** `report_document` builds a record and `render_report_document` only formats
it, and a reader of that code expects two things beside it. A template engine — Jinja2, or
`string.Template` — for the formatting half. And the record written beside the report as
`report.json`, the way `fix-brief.json` sits beside the fix brief.

**Declined.** The pack is standard library only and installs by copying files, Windows
included. Jinja2 would need an install or a vendored copy, with MarkupSafe beside it.
`string.Template` substitutes names but cannot loop or branch, and every section of the
report does both. Markdown's tables, its whitespace rules and the escaping every worker
string needs would sit inside template syntax, where they are harder to see than in a
function. With the renderer handed only data, one plain function per section is the
template.

The record is not written because nothing reads it. `fix-brief.json` is on disk because an
agent fixes from it. A `report.json` would be a published file with no reader: it would join
`PUBLISHED_FILES` and the run-directory inventory, the reference docs would describe it,
and every run directory written before it would lack it. The record holds JSON values only
— strings, numbers, booleans, `None`, lists and dicts — so writing it is one call once
something needs it.

**What would change it.** For a template engine: a dependency the pack takes on for another
reason, or a report format edited by someone who does not read Python. For `report.json`: a
reader — a tool or an agent step that needs the report's facts without parsing its
Markdown. It would then be a published file with a schema, as the fix brief's record is.

## Commands are written for bash, with a PowerShell version only where the two differ

**Proposed.** The fix brief and the report print commands someone will paste, and the reader
may be in bash, PowerShell or CMD. A reader expects one of three things. One form that works
in all three shells. A form for each shell, CMD included. Or no printed commands at all, and
a subcommand that runs a recorded argv by its id.

**Declined.** One form for all three shells works only for arguments holding no `"`, `$`,
backtick, `!`, `%`, newline or trailing backslash, and no empty argument. Most reproductions
fall outside that, because they are `python3 -c` with a multi-line program or a quoted string.
CMD cannot take a pasted argument that spans lines under any quoting, so it gets no form, and
the brief tells its user to run the commands in PowerShell. A form for Windows PowerShell 5.1
would be a second PowerShell dialect, with its own escaping for every argument holding a `"`,
an empty one, and one holding whitespace that ends in a backslash. A command 5.1 would change
is marked as needing 7.3 or later instead. A rerun subcommand is right in every shell, but it
hides the command a fixer wants to read and change. It also needs the installed skill's path,
which differs by runtime, and it adds a way to run recorded commands to the skill. So each
command prints in bash's quoting, and a PowerShell version follows wherever its text differs.
That is chiefly an argument holding an apostrophe, and also one holding a character bash
leaves bare and PowerShell does not: a leading `@`, a `,`, a `%`, `--%` itself, or a leading
dash with a `.` or `:`.
The report has no PowerShell form of its own and says so once, pointing at the brief.

The sentence naming the shell prints only where a command quotes an argument. A command of
plain words reads the same in all three shells, so a brief or report holding nothing else
carries no shell sentence.

**What would change it.** A rerun command from the brief's own data: `fix-brief.json` keeps
every command as an argv list, so a consumer can build any shell's form from it. A Windows
runner showing that 5.1 changes an argument the note does not mark moves the mark, not the
form. The mark already covers an argument holding whitespace and ending in a backslash: 5.1
quotes it without doubling the backslash, which then escapes the closing quote.

## A unit that published an error is not reopened

**Proposed.** A lane command that failed on every unit could publish an error for each before
anyone corrected it, and a resolution is written once, so those units cannot run again. A
reader expects a `resolve-unit --reopen` that undoes the error and lets the corrected command
retry.

**Declined, as a scope decision.** Two guards stop the commonest such command, one that
cannot reach its directories or never closes its answer, before it exhausts every unit: the
smoke test stops a command that cannot read its input or write its output before
any unit launches, and a lane and mode that has never had an answer accepted charges nothing
for a `no-reply` and pauses after two. They do not cover every command that fails on every
unit. One that closes each reply with an object the unit's schema refuses is `refused`,
which charges, and so is one that fails on some units only — a wrapper that cuts long
output short passes the smoke test and lands short answers, so its lane has an accepted
answer, and a long answer that loses its closing object then charges and can exhaust its
unit. Both are rarer than a command that cannot reach its directories. The recovery is
`route --redo` for a verifier or a later unit, and a new run for a reader, whose error
`route --redo` keeps.

**What would change it.** Either case occurring in practice. The fix is then `--reopen`
written as a resolution of its own, recorded beside the error it supersedes, so the rule that
a resolution is written once still holds.

## `writers` is the operator's claim, not something the driver checks

**Proposed.** Running more than one write-capable unit at once is safe only when their work
does not collide: separate copies of the tree still share ports, caches, credentials and
anything the build writes outside the copy. A reader expects the driver to detect that, or
to isolate the units further, before it lets `writers` rise above one.

**Declined.** Nothing the driver can see answers it. Whether two builds of this tree can run
side by side depends on the tree and the machine, which the operator knows and the driver
does not. So the default is one at a time, a higher value is the operator saying the units
do not collide, and the preview, `dispatch.json` and the report print the value that ran, so
the claim travels with every verdict it covers. The driver enforces what it can measure: the
count, each lane's `slots`, and disk headroom for every writer still running.

**What would change it.** A way to run a write-capable unit that isolates it from the others
by construction, such as a container per unit, which would make the claim unnecessary rather
than checked.

## The driver has no runtime-specific checks; the smoke test is the check

**Proposed.** A runtime can refuse to read outside the directories its command grants, so a
reader expects the driver to recognize that runtime's command and require the flag that grants
the input directory, or to read its refusal text.

**Declined.** A lane's commands are data, and the driver names no product. A rule keyed on one
runtime's flags or wording breaks the day that runtime changes either, says nothing about the
next runtime, and makes the driver the place a runtime's behavior is tracked. The smoke test
asks the question every runtime has to answer — can this command read what the unit is
given and write where it is told — by having the worker do exactly that, and Python judges
the result. The preview's warning compares a lane's two commands against each other, which
holds for any runtime. A runtime's own wording stays in the adapter, as
`provider_fault_patterns` already does.

**What would change it.** A failure the smoke test cannot reach because it is specific to one
runtime and invisible in a small task. Even then, the fix is a better generic check, not a
named one.

## Untrusted mode runs nothing, not even in a container

**Proposed.** Keep the reproductions in an untrusted run and put them in a container, or
behind a flag that lets the operator run them anyway. A reading that a run could have
settled is a weaker verdict, and the run is what this skill's fourth rule is for.

**Declined.** The tree is untrusted because its code may be hostile, and a container is a
boundary somebody has to configure correctly on every host the pack ships to, which nothing
inside a run can confirm. A flag that runs it anyway is the same
decision made at the worst moment, by whoever is in a hurry. So nothing runs: no probe, no
reproduction, no failing test, and `test_patches` on is refused rather than quietly
dropped, because a failing test counts only once it has run. Verifiers judge by reading,
the engine refuses a verdict that claims a run, and the report and the fix brief say what
was not run, so a reading is never presented as a pass.

**Claude, or a confined Codex, and the supervisor checks it.** Codex with its shell
disabled cannot read files, and with its read-only sandbox it can still run the tree's code
and read the home directory. Claude's tool list can hold reading and searching alone; a
Codex permission profile can hold the shell to reading one directory. The flags that make
either so are easy to get wrong
in a config, and some are not obvious: `--tools` alone keeps the user's MCP
connectors; a settings file, the tree's or the user's, can run a hook or a key helper or
grant reads outside the tree, so `--setting-sources=` loads none; and
`--settings '{"disableAllHooks":true}'` stops plugins' hooks. So the supervisor judges every
argv it launches, after its markers are filled, against an allow-list of flags, and the
driver asks it the same question before planning.

**Each Claude unit starts outside the snapshot.** The organization's managed hooks and
helpers run whatever the command line says, and one that names a script by a relative path
would find the snapshot's copy. So the driver gives an untrusted Claude no `--cwd`: the
supervisor starts it in an empty directory, the driver names the unit's working directory
and its input with `--untrusted-read`, the lane's command grants both with `--add-dir`, and
the prompt says where the working directory is, since the payload's paths are relative to
it. The supervisor refuses any other grant. diff-review's DECISIONS gives the reason for
each of these settings.

**What would change it.** A sandbox the pack can verify from inside the run, on every
platform it ships to, that holds a process to reading one directory. Then a reproduction
could run in it and the fourth rule would return.

## Untrusted mode admits a confined Codex, and falls back to Claude

**Proposed.** Keep untrusted mode on Claude alone: one product's tool list is the whole
guarantee, and a second product doubles what has to be right.

**Declined.** Two Claude lanes are one model, so every finding is checked by
the model that raised it, and rule 3 is kept in form only. Codex's permission profile holds
its shell to reading the minimal system paths and one directory, with no write and no
network, and the operating system enforces it: bubblewrap on Linux, Seatbelt on macOS.
So Codex can read the tree, and any command it runs can read nothing else of the user's
but, on Linux, Codex's own program file, which the supervisor grants, write nothing
and reach no network. It is still told to run nothing. Seven choices follow:

- The supervisor admits one spelling: `codex exec` with the user's config and rules
  ignored, approvals never, a profile granting `:minimal` and the launch directory read,
  network off, web search off, and each feature that reaches past the sandbox switched off
  by name. `--sandbox` and `sandbox_mode` are refused in every spelling, since each replaces
  the profile with the older sandbox, which reads the home directory. So are `--trust`,
  `-o`, whose file Codex writes outside the sandbox, and every flag or setting it does
  not know, as for Claude.
- The readable directory is the unit's own: the snapshot for a reader, the copy for a
  verifier. The supervisor checks it against `--cwd`, so a profile for any other directory
  never starts. The payload sits outside, so it goes on stdin.
- Before planning, the driver asks Codex's own sandbox, with the lane's profile, to read a
  file it is granted and to fail to read the file beside it, write, or connect. Where it
  cannot, the run stops, and `--accept-one-model` lets the lane run the Claude lane's
  command: a run with one model is weaker, so the operator chooses it rather than finding
  one line about it afterwards; a run
  with an unconfined Codex is not a review of untrusted code. The reason goes to stdout,
  the progress log, `dispatch.json` and the report, and the rung derived from two Claude
  lanes says one model.
- A run that fell back is pinned as such, so a resume whose check now passes is refused
  rather than mixing two models in one lane.
- On macOS the supervisor adds `/tmp`, `/private/tmp`, `/var/tmp` and `/private/var/tmp`
  to the profile with access `'none'`. Without them a command under the profile can list
  `/tmp`, read and change another program's file there, and write `/var/tmp`; with them it
  can do none of these. The supervisor adds them after it judges the command, so the
  spelling is the same everywhere: bubblewrap already hides those folders on Linux, an
  entry there would also hide a reviewed directory under `/tmp`, and Codex on Windows
  refuses a POSIX path. A denied folder hides what lies under it, so on macOS a reviewed
  directory there is refused, and a run directory there sends the lane to Claude. The
  check asks about `/tmp` and `/var/tmp` itself, so a release that reopens them falls back
  rather than leaks.
- The supervisor also adds `shell_environment_policy.inherit='core'` on every platform.
  Without it a command under the profile sees every variable of the caller's environment,
  one named `*_API_KEY` or `*_TOKEN` included, and can put it in the report; with it, it
  sees only basic ones such as `PATH` and `HOME`. Codex keeps its own environment, so its sign-in still works.
- The check's interpreter may read its own installation. Python installed under the home
  directory, or under `/Library/Frameworks` or `/opt/hostedtoolcache` where the minimal paths do not reach,
  cannot start inside the profile, and a check that cannot start sends the lane to Claude
  without testing confinement at all. The grant is the check's
  alone; a unit runs the profile as written.

On Windows the check always fails, so a run with a Codex lane needs `--accept-one-model`
and the lane runs Claude. Codex there refuses a profile
that restricts reads unless its elevated sandbox runs, and the elevated sandbox refuses
any profile that does not read the whole disk.

**What would change it.** A Codex release that drops the profile, renames a feature the
switches name (Codex refuses an unknown one, so the check fails), or adds a
way out the switches do not close. Each is a change to the supervisor's allow-list. A
Windows sandbox that can hold reads to one directory would bring the lane to Windows.

## A verifier names the real-use reason for every rating, and a bad one is dropped

**Proposed.** Keep the verifier's rating as an exception: leave the reader's level unless
it is wrong, and revise it with a rationale only then.

**Declined.** With revision optional, a verifier can describe an ordinary user meeting the
failure and leave the reader's `minor` rating unexamined. So every verdict that does not
refute carries a revision, kept level included, with a `reason` from five: `ordinary use`,
`outside attacker`, `unusual setup`, `odd timing`, `does not apply`. The brief ties each to
its levels, and `findings.json` keeps the reason in the revision. Four choices follow:

- A `reason` outside the five, or none, is dropped and the revision kept. The default
  dispatch does not enforce the reply schema, so refusing would make the finding
  `unresolved` over a label. A saved revision with no `reason` must stay readable.
- The engine does not check the reason against the level. The verifier's revision
  sets the final level, and `findings.json` records the level and the reason.
- The report prints "Severity revised" only when the level changed. A kept level's reason
  is in `findings.json`.
- A user on an ordinary setup who follows the docs and quietly gets less than they promise
  is `ordinary use`, even when the result is safe, and the verifier brief says so with an
  example, because following the docs is easy to mistake for an `unusual setup` the user
  made. The coverage brief leaves it out: a gap is an untested input, not a feature that
  does less.

**What would change it.** Verifiers giving a reason that disagrees with their level. That
is the case for the report to flag the pair.
