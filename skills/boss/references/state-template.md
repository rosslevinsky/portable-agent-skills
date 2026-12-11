# Boss state

Written by the boss session only, in full each time, never appended to. Keep it near 80
lines: it holds the current picture, and history belongs in each tab's own handoff files and
in `decisions.jsonl`. The tab columns come from `snapshot.json`; copy them, do not edit that
file.

Last written: <date and time>

## 1. Tabs

| Tab | Window name | Messaging name | Folder | Session ID | Owns | State | Waits on |
|---|---|---|---|---|---|---|---|
| <N> | <name> | <name> | <path> | <id> | <work this tab owns> | <working, idle, blocked> | <who or what> |

## 2. Duties between tabs

One line each: the duty, the tabs that share it, and the condition that triggers it. For
example: "whichever of the two pull requests merges second resolves the README conflict."

## 3. Decisions waiting on the user

One line each, with the tab it concerns and the evidence the user needs.

## 4. Last 10 changes

Newest first. Drop the oldest when an eleventh arrives.
