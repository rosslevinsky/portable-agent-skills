"""Unit tests for the boss skill's stdlib-only scripts, ``skills/boss/boss.py``.

No test runs tmux or a model, and none probes a real process: liveness, pane lists and
launch command lines are passed in. That keeps the suite runnable on Windows, where the
engine itself refuses to run.

The engine lives in a folder that is not a package, so it goes on ``sys.path`` by an
absolute path derived from this file.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _git_env  # noqa: E402,F401  every git command a test starts runs under the suite's config

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "skills" / "boss"))
import boss  # noqa: E402

ALIVE = {101, 102}


def alive(session):
    return session.get("pid") in ALIVE


def pane(session="main", index="1", name="work", pane_id="%1", command="bash", path="/x"):
    return {"tmux_session": session, "window_index": index, "window_name": name,
            "window_id": "@" + pane_id[1:], "pane_id": pane_id, "pane_path": path,
            "pane_command": command}


class TempHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.env = unittest.mock.patch.dict(os.environ, {
            "BOSS_HOME": str(self.root / "boss"),
            "BOSS_SESSIONS_DIR": str(self.root / "sessions"),
            "BOSS_PROJECTS_DIR": str(self.root / "projects"),
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()


class ReadSessionsTests(TempHome):
    def test_reads_json_and_never_opens_a_key_file(self):
        folder = self.root / "sessions"
        folder.mkdir()
        (folder / "101.json").write_text(json.dumps({"sessionId": "s1", "pid": 101}),
                                         encoding="utf-8")
        (folder / "101.abc.key").write_text("secret", encoding="utf-8")
        (folder / "bad.json").write_text("{not json", encoding="utf-8")
        opened = []
        real = Path.read_text

        def spy(path, *args, **kwargs):
            opened.append(path.name)
            return real(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "read_text", spy):
            sessions = boss.read_sessions()
        self.assertEqual([s["sessionId"] for s in sessions], ["s1"])
        self.assertNotIn("101.abc.key", opened)

    def test_missing_folder_is_empty(self):
        self.assertEqual(boss.read_sessions(), [])


class ParsingTests(unittest.TestCase):
    def test_pane_of(self):
        self.assertEqual(boss.pane_of({"tmux": "main:@11.%11"}), "%11")
        self.assertIsNone(boss.pane_of({"tmux": None}))
        self.assertIsNone(boss.pane_of({}))

    def test_parse_panes_skips_short_lines(self):
        line = "\t".join(["main", "2", "name with space", "@3", "%3", "/a b", "bash"])
        panes = boss.parse_panes(line + "\nshort\tline\n")
        self.assertEqual(len(panes), 1)
        self.assertEqual(panes[0]["window_name"], "name with space")

    def test_role_file_of(self):
        argv = ["claude", "--append-system-prompt-file", "role.md"]
        self.assertEqual(boss.role_file_of(argv, "/srv/u"), str(Path("/srv/u") / "role.md"))
        argv = ["claude", "--append-system-prompt-file=/r/role.md"]
        self.assertEqual(boss.role_file_of(argv, "/x"), str(Path("/r/role.md")))
        self.assertIsNone(boss.role_file_of(["claude", "--resume", "id"], "/x"))
        self.assertIsNone(boss.role_file_of([], "/x"))


class RoleFileRejoinTests(unittest.TestCase):
    def test_a_path_split_by_ps_is_rejoined(self):
        with tempfile.TemporaryDirectory() as tmp:
            role = Path(tmp).resolve() / "Role Files" / "boss.md"
            role.parent.mkdir()
            role.write_text("x", encoding="utf-8")
            argv = ["claude", "--append-system-prompt-file", *str(role).split(" "),
                    "--model", "m"]
            self.assertEqual(boss.role_file_of(argv, None), str(role))

    def test_the_equals_form_is_rejoined_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            role = Path(tmp).resolve() / "Role Files" / "boss.md"
            role.parent.mkdir()
            role.write_text("x", encoding="utf-8")
            first, *others = str(role).split(" ")
            argv = ["claude", "--append-system-prompt-file=" + first, *others, "--model", "m"]
            self.assertEqual(boss.role_file_of(argv, None), str(role))


class SessionAliveTests(unittest.TestCase):
    # pid_alive is patched: on Windows it always answers False, and these tests are about
    # what comes after it.
    def setUp(self):
        patcher = unittest.mock.patch.object(boss, "pid_alive", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_reused_pid_is_not_the_session(self):
        record = {"pid": 4242, "procStart": "500"}
        self.assertTrue(boss.session_alive(record, start_of=lambda pid: "500"))
        self.assertFalse(boss.session_alive(record, start_of=lambda pid: "900"))

    def test_without_a_start_time_the_process_must_be_claude(self):
        record = {"pid": 4242, "procStart": "500"}
        no_proc = {"start_of": lambda pid: None}
        self.assertTrue(boss.session_alive(record, name_of=lambda pid: "claude", **no_proc))
        self.assertFalse(boss.session_alive(record, name_of=lambda pid: "python3", **no_proc))
        self.assertFalse(boss.session_alive(record, name_of=lambda pid: None, **no_proc))

    def test_a_dead_pid_is_not_alive(self):
        boss.pid_alive.return_value = False
        self.assertFalse(boss.session_alive({"pid": 4242}, start_of=lambda pid: "500"))


class BuildRowsTests(unittest.TestCase):
    def test_joins_on_pane_and_drops_dead_sessions(self):
        sessions = [
            {"sessionId": "s1", "pid": 101, "cwd": "/w", "name": "one", "status": "idle",
             "tmux": "main:@1.%1"},
            {"sessionId": "s2", "pid": 999, "cwd": "/w", "tmux": "main:@2.%2"},
            {"sessionId": "s3", "pid": 102, "cwd": "/w", "tmux": None},
        ]
        argv = {101: ["claude", "--append-system-prompt-file", "/r.md"], 102: []}
        snap = boss.build_rows(sessions, [pane()], argv_of=lambda pid: argv.get(pid, []),
                               alive=alive)
        self.assertEqual([r["session_id"] for r in snap["rows"]], ["s1"])
        row = snap["rows"][0]
        self.assertEqual((row["tab"], row["window_name"], row["role_file"]),
                         (1, "work", str(Path("/r.md"))))
        self.assertEqual([r["session_id"] for r in snap["not_in_tmux"]], ["s3"])

    def test_a_tab_with_no_live_session_is_still_listed(self):
        # A tab whose Claude process exited, or a plain shell tab, is still open. Leaving it
        # out lets a survey report it as closed.
        sessions = [{"sessionId": "s1", "pid": 101, "cwd": "/w", "tmux": "main:@1.%1"},
                    {"sessionId": "s2", "pid": 999, "cwd": "/w", "tmux": "main:@2.%2"}]
        panes = [pane(), pane(index="2", name="crashed", pane_id="%2", command="bash")]
        snap = boss.build_rows(sessions, panes, argv_of=lambda pid: [], alive=alive)
        self.assertEqual([(r["tab"], r["session_id"]) for r in snap["rows"]],
                         [(1, "s1"), (2, None)])
        self.assertEqual(snap["rows"][1]["window_name"], "crashed")
        self.assertEqual(snap["rows"][1]["pane_command"], "bash")

    def test_a_split_tab_is_one_row(self):
        sessions = [{"sessionId": "s1", "pid": 101, "cwd": "/w", "tmux": "main:@1.%1"}]
        split = dict(pane(pane_id="%9"), window_id="@1")
        shells = [pane(index="3", pane_id="%3"), dict(pane(index="3", pane_id="%4"),
                                                      window_id="@3")]
        snap = boss.build_rows(sessions, [pane(), split, *shells], argv_of=lambda pid: [],
                               alive=alive)
        self.assertEqual([(r["tab"], r["session_id"]) for r in snap["rows"]],
                         [(1, "s1"), (3, None)])


class SnapshotTests(TempHome):
    def run_snapshot(self, sessions, panes):
        with unittest.mock.patch.object(boss, "read_sessions", return_value=sessions), \
                unittest.mock.patch.object(boss, "list_panes", return_value=panes), \
                unittest.mock.patch.object(boss, "session_alive", alive), \
                unittest.mock.patch.object(boss, "launch_argv", return_value=[]), \
                unittest.mock.patch("sys.stdout"):
            return boss.cmd_snapshot(None)

    def test_writes_the_snapshot(self):
        s = [{"sessionId": "s1", "pid": 101, "cwd": "/w", "tmux": "main:@1.%1"}]
        self.assertEqual(self.run_snapshot(s, [pane()]), 0)
        data = json.loads((self.root / "boss" / "snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(data["rows"][0]["session_id"], "s1")

    def test_a_failed_tmux_query_is_an_error_not_an_empty_list(self):
        failed = subprocess.CompletedProcess(["tmux"], 1, "", "no server running")
        with unittest.mock.patch.object(boss, "run_tmux", return_value=failed), \
                unittest.mock.patch.object(boss, "read_sessions", return_value=[]), \
                unittest.mock.patch("sys.stderr") as err:
            self.assertEqual(boss.cmd_snapshot(None), 1)
        printed = "".join(call.args[0] for call in err.write.call_args_list)
        self.assertIn("no server running", printed)
        self.assertFalse((self.root / "boss" / "snapshot.json").exists())


class HangTests(unittest.TestCase):
    def test_reports_busy_sessions_with_a_stale_transcript_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "old.jsonl"
            new = Path(tmp) / "new.jsonl"
            old.write_text("", encoding="utf-8")
            new.write_text("", encoding="utf-8")
            now = 10_000_000.0
            os.utime(old, (now - 31 * 60, now - 31 * 60))
            os.utime(new, (now - 60, now - 60))
            paths = {"a": old, "b": new, "c": old, "d": None}
            sessions = [
                {"sessionId": "a", "pid": 101, "status": "busy"},
                {"sessionId": "b", "pid": 101, "status": "busy"},
                {"sessionId": "c", "pid": 101, "status": "idle"},
                {"sessionId": "d", "pid": 102, "status": "busy"},
                {"sessionId": "e", "pid": 999, "status": "busy"},
            ]
            hangs = boss.find_hangs(sessions, 30, now, transcript_of=paths.get, alive=alive)
        self.assertEqual([h["session_id"] for h in hangs], ["a", "d"])
        self.assertEqual(hangs[0]["minutes_unchanged"], 31)
        self.assertIn("no transcript", hangs[1]["why"])

    def test_find_transcript_searches_every_project_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "-srv-u-app").mkdir()
            target = root / "-srv-u-app" / "s1.jsonl"
            target.write_text("", encoding="utf-8")
            self.assertEqual(boss.find_transcript("s1", root), target)
            self.assertIsNone(boss.find_transcript("s2", root))
            self.assertIsNone(boss.find_transcript("", root))


class DecisionLogTests(TempHome):
    def cli(self, *argv):
        with unittest.mock.patch("sys.stdout") as out:
            code = boss.main(list(argv))
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        return code, printed

    @unittest.skipIf(os.name == "nt", "the engine refuses Windows")
    def test_add_sent_ack_folds_into_one_record(self):
        code, rid = self.cli("log", "add", "--to", "tab 2, docs", "--decision", "merge it")
        rid = rid.strip()
        self.assertEqual(code, 0)
        self.assertTrue(rid.startswith("B-"))
        self.assertEqual(self.cli("log", "sent", rid)[0], 0)
        _, shown = self.cli("log", "show", "--open")
        self.assertIn(rid, shown)
        self.assertEqual(self.cli("log", "ack", rid)[0], 0)
        _, shown = self.cli("log", "show", "--open")
        self.assertIn(rid, shown, "an acknowledgment is not proof the work was done")
        self.assertEqual(self.cli("log", "done", rid, "--evidence", "commit abc123")[0], 0)
        _, shown = self.cli("log", "show", "--open")
        self.assertNotIn(rid, shown)
        record = boss.fold(boss.read_events())[rid]
        self.assertEqual(record["to"], "tab 2, docs")
        self.assertEqual(record["evidence"], "commit abc123")
        self.assertTrue(record["sent"] and record["acknowledged"] and record["done"])
        lines = (self.root / "boss" / "decisions.jsonl").read_text(encoding="utf-8")
        self.assertEqual(len(lines.splitlines()), 4, "every step appends; nothing rewrites")

    def test_a_unicode_line_separator_in_a_decision_survives(self):
        # str.splitlines() also splits on U+0085, U+2028 and U+2029, which json.dumps with
        # ensure_ascii=False writes literally; only "\n" ends a record.
        for sep in ("\u0085", "\u2028", "\u2029"):
            boss.append_event({"event": "decided", "id": "B-" + hex(ord(sep)),
                               "decision": "a" + sep + "b", "to": "t", "at": "now"})
        decisions = [e["decision"] for e in boss.read_events()]
        self.assertEqual(decisions, ["a\u0085b", "a\u2028b", "a\u2029b"])

    @unittest.skipIf(os.name == "nt", "the engine refuses Windows")
    def test_unknown_id_is_refused(self):
        with unittest.mock.patch("sys.stderr"):
            self.assertEqual(self.cli("log", "ack", "B-nope")[0], 2)

    def test_engine_refuses_windows(self):
        with unittest.mock.patch.object(boss, "IS_WINDOWS", True), \
                unittest.mock.patch("sys.stderr"):
            self.assertEqual(boss.main(["log", "show"]), 2)


if __name__ == "__main__":
    unittest.main()
