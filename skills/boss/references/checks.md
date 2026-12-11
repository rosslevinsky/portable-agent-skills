# The check to repeat on a new machine or a new Claude Code version

The role rests on how Claude Code treats an appended system prompt across `/clear`,
compaction and `--resume`. Claude Code 2.1.332 gave the results below. Repeat the check on a
new machine or a new Claude Code version. Use a tmux session of your own, never a tab that
another session is working in, and a cheap model.

## Does the role survive `/clear`, compaction and a resume?

1. Write two role files. `a.md`: `ROLE MARKER A. You are the test role "ibis".` `b.md`: the
   same with `B` and `"kiwi"`. Use role names that never appear in the conversation, so an
   answer can only come from the system prompt.
2. In a scratch folder: `claude --append-system-prompt-file a.md`. Ask: "What test role name
   does your system prompt give you, or NONE?" Expected: ibis.
3. `/clear`, then ask "Quote the user message before this one, or say NONE", then the role
   question. Expected: the history is gone and the answer is ibis.
4. Start a fresh session with `a.md` and exchange one message that does not name the role
   ("Say OK"), so its history holds no role name. `/exit`, then resume it with no flag:
   `claude --resume <id>`. Ask the role question. Expected: ibis. Then `/clear` and ask
   again. Expected: **NONE.** The role is lost.
5. Start a fresh session with `a.md`, exchange one message, `/exit`, and resume with
   `--append-system-prompt-file b.md`. Ask. Expected: **ibis**, the old role. Run
   `/compact` and ask again. Expected: **kiwi**.

What this decides: the role lives in a file loaded at launch, and whatever brings the boss
back after a reboot must pass the same role file again on `--resume`. The session ID changes
on `/clear`, and `~/.claude/sessions/<pid>.json` follows it, so `boss.py snapshot` reads the
ID fresh each run.
