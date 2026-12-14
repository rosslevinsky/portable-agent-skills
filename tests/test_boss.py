"""Unit tests for the boss skill's stdlib-only scripts, ``skills/boss/boss.py``.

No test runs tmux or a model, and none probes a real process: liveness, pane lists and
launch command lines are passed in. That keeps the suite runnable on Windows, where the
engine itself refuses to run.

The engine lives in a folder that is not a package, so it goes on ``sys.path`` by an
absolute path derived from this file.
"""

import json
import os
import shlex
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
        # The boss's files, sessions and transcripts all sit under this one folder.
        self.env = unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()


class WhereTests(unittest.TestCase):
    PANES = [{"pane_id": "%9", "window_index": "4", "window_name": "docs", "tmux_session": "0"}]
    SESSION = {"pid": 300, "tmux": "0:@8.%9", "cwd": "/x"}

    def test_names_the_tab_when_its_pane_runs_the_session(self):
        text = boss.where(self.SESSION, self.PANES, holds=lambda pane, pid: True)
        self.assertTrue(text.startswith("tab 4 (docs) in tmux session 0"), text)

    def test_a_pane_with_the_same_id_on_another_server_is_not_named(self):
        text = boss.where(self.SESSION, self.PANES, holds=lambda pane, pid: False)
        self.assertTrue(text.startswith("tmux 0:@8.%9"), text)

    def test_pane_holds_walks_up_from_the_session_to_the_panes_process(self):
        answer = subprocess.CompletedProcess(["tmux"], 0, "100\n", "")
        parents = {300: 200, 200: 100}
        with unittest.mock.patch.object(boss, "run_tmux", return_value=answer):
            self.assertTrue(boss.pane_holds("%9", 300, parent_of=parents.get))
            self.assertFalse(boss.pane_holds("%9", 300, parent_of={300: 1}.get))


class ClaudeDirTests(unittest.TestCase):
    def test_follows_claude_config_dir(self):
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/srv/cfg"}, clear=False):
            self.assertEqual(boss.sessions_dir(), Path("/srv/cfg") / "sessions")
            self.assertEqual(boss.projects_dir(), Path("/srv/cfg") / "projects")

    def test_the_boss_files_follow_it_too(self):
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/srv/cfg"}, clear=False):
            self.assertEqual(boss.boss_home(), Path("/srv/cfg") / "boss")

    def test_defaults_to_the_home_folder(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertEqual(boss.sessions_dir(), boss.HOME / ".claude" / "sessions")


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
    def test_a_long_prompt_after_the_flag_is_not_an_error(self):
        # Joined words past the path can make a name too long for the filesystem.
        # The role's folder exists, so the long joined name is what the lookup fails on.
        with tempfile.TemporaryDirectory() as tmp:
            role = str(Path(tmp).resolve() / "role.md")
            argv = ["claude", "--append-system-prompt-file", role, "--model", "x",
                    "a" * 300, "b" * 300]
            self.assertEqual(boss.role_file_of(argv, None), role)

    def test_a_split_path_with_a_lone_hyphen_is_rejoined(self):
        # macOS ps output for a skill under a folder such as "OneDrive - Work".
        with tempfile.TemporaryDirectory() as tmp:
            role = Path(tmp).resolve() / "OneDrive - Work" / "role.md"
            role.parent.mkdir()
            role.write_text("x", encoding="utf-8")
            argv = ["claude", "-n", "boss", "--append-system-prompt-file",
                    *str(role).split(" "), "/boss"]
            self.assertEqual(boss.role_file_of(argv, None), str(role))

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
        no_proc = {"start_of": lambda pid: None, "argv_of": lambda pid: ["python3", "x.py"]}
        self.assertTrue(boss.session_alive(record, name_of=lambda pid: "claude", **no_proc))
        self.assertFalse(boss.session_alive(record, name_of=lambda pid: "python3", **no_proc))
        self.assertFalse(boss.session_alive(record, name_of=lambda pid: None, **no_proc))

    def test_without_a_start_time_claude_run_under_node_counts(self):
        record = {"pid": 4242, "procStart": "500"}
        node = {"start_of": lambda pid: None, "name_of": lambda pid: "node"}
        self.assertTrue(boss.session_alive(
            record, argv_of=lambda pid: ["node", "/usr/local/bin/claude", "-n", "boss"], **node))
        npm = "/usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js"
        self.assertTrue(boss.session_alive(record, argv_of=lambda pid: ["node", npm], **node))
        # ps splits a path with a space in it.
        spaced = ["node", "/Volumes/Shared", "Tools/node_modules/@anthropic-ai/claude-code/cli.js"]
        self.assertTrue(boss.session_alive(record, argv_of=lambda pid: spaced, **node))
        self.assertFalse(boss.session_alive(
            record, argv_of=lambda pid: ["node", "/srv/app/server.js"], **node))
        # A later argument naming a claude path is not the script node runs.
        other = ["node", "/srv/tools/index.js", "/srv/projects/claude"]
        self.assertFalse(boss.session_alive(record, argv_of=lambda pid: other, **node))

    def test_without_a_start_time_the_native_versioned_binary_counts(self):
        record = {"pid": 4242, "procStart": "500"}
        native = {"start_of": lambda pid: None, "name_of": lambda pid: "2.1.346"}
        self.assertTrue(boss.session_alive(
            record, argv_of=lambda pid: ["claude", "-n", "boss"], **native))
        self.assertFalse(boss.session_alive(
            record, argv_of=lambda pid: ["python3", "x.py"], **native))

    def test_without_a_start_time_another_program_under_claude_does_not_count(self):
        record = {"pid": 4242, "procStart": "500"}
        argv = ["python3", "/opt/u/.claude/skills/boss/boss.py", "check-start"]
        self.assertFalse(boss.session_alive(record, start_of=lambda pid: None,
                                            name_of=lambda pid: "python3",
                                            argv_of=lambda pid: argv))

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


class StartCheckBase(unittest.TestCase):
    """A real role file and a file that is not the role, both in a temporary folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.role = self.root / "role.md"
        self.role.write_text("# The boss role\n\n" + boss.ROLE_MARKER + ". You coordinate.\n",
                             encoding="utf-8")
        self.other_role = self.root / "reviewer.md"
        self.other_role.write_text("You are a reviewer.\n", encoding="utf-8")
        self.argv = {}

    def session(self, pid, name, role=None, started=None):
        self.argv[pid] = (["claude", "-n", name, "--append-system-prompt-file", str(role)]
                          if role else ["claude", "-n", name])
        return {"pid": pid, "name": name, "cwd": str(self.root), "tmux": f"main:@{pid}.%{pid}",
                "startedAt": pid if started is None else started}

    def report(self, me, sessions):
        return boss.start_report(me, sessions, argv_of=lambda pid: self.argv.get(pid, []),
                                 alive=alive)


class StartReportTests(StartCheckBase):
    def test_started_with_the_role_and_named_boss_passes(self):
        me = self.session(101, "boss", self.role)
        self.assertEqual(self.report(me, [me]), ([], [], []))

    def test_started_without_the_role_fails(self):
        me = self.session(101, "docs")
        problems, _, _ = self.report(me, [me])
        self.assertTrue(any("without --append-system-prompt-file" in p for p in problems))
        self.assertTrue(any("not 'boss'" in p for p in problems))

    def test_a_role_file_that_is_not_the_boss_role_fails(self):
        me = self.session(101, "boss", self.other_role)
        problems, _, _ = self.report(me, [me])
        self.assertTrue(any("not the boss role" in p for p in problems))

    def test_the_role_without_the_name_fails(self):
        me = self.session(101, "work", self.role)
        problems, _, _ = self.report(me, [me])
        self.assertEqual(len(problems), 1)
        self.assertIn("cannot message it as the boss", problems[0])

    def test_named_boss_without_the_role_fails_and_says_it_holds_the_name(self):
        me = self.session(101, "boss")
        problems, _, _ = self.report(me, [me])
        self.assertTrue(any("holds the messaging name boss without the role" in p
                            for p in problems))

    def test_another_session_named_boss_without_the_role_is_a_warning(self):
        me = self.session(101, "boss", self.role)
        impostor = self.session(102, "boss")
        problems, warnings, bosses = self.report(me, [me, impostor])
        self.assertEqual((problems, bosses), ([], []))
        self.assertEqual(len(warnings), 1)
        self.assertIn("without the boss role", warnings[0])
        self.assertIn("pid 102", warnings[0])

    def test_another_session_with_the_role_is_returned_as_a_boss(self):
        me = self.session(101, "docs")
        real = self.session(102, "boss", self.role)
        _, warnings, bosses = self.report(me, [me, real])
        self.assertEqual(warnings, [])
        self.assertEqual([s["pid"] for s in bosses], [102])

    def test_a_file_that_only_quotes_the_marker_is_not_the_role(self):
        # SKILL.md quotes the sentence mid-line; launching with it must not pass.
        me = self.session(101, "boss", boss.SKILL_DIR / "SKILL.md")
        problems, _, _ = self.report(me, [me])
        self.assertTrue(any("not the boss role" in p for p in problems))

    def test_of_two_bosses_the_newer_fails_and_the_older_is_warned(self):
        older = self.session(101, "boss", self.role, started=1000)
        newer = self.session(102, "boss", self.role, started=2000)
        problems, _, bosses = self.report(newer, [older, newer])
        self.assertTrue(any("before this one" in p for p in problems))
        self.assertEqual([s["pid"] for s in bosses], [101])
        problems, warnings, bosses = self.report(older, [older, newer])
        self.assertEqual((problems, bosses), ([], []))
        self.assertTrue(any("after this one" in w and "pid 102" in w for w in warnings))

    def test_an_ordinary_session_is_pointed_only_at_the_oldest_boss(self):
        me = self.session(101, "docs")
        older = self.session(102, "boss", self.role, started=1000)
        newer = self.session(103, "boss", self.role, started=2000)
        _, _, bosses = self.report(me, [me, newer, older])
        self.assertEqual([s["pid"] for s in bosses], [102])

    def test_an_older_boss_that_cannot_be_read_stops_the_newer_one(self):
        older = self.session(101, "boss", self.role, started=1000)
        newer = self.session(102, "boss", self.role, started=2000)
        self.argv[101] = []
        problems, _, _ = self.report(newer, [older, newer])
        self.assertTrue(any("cannot tell which of the two is the boss" in p for p in problems))

    def test_an_unreadable_peer_is_not_called_an_impostor(self):
        me = self.session(101, "boss", self.role)
        peer = self.session(102, "boss", self.role)
        self.argv[102] = []
        problems, warnings, bosses = self.report(me, [me, peer])
        self.assertEqual((problems, bosses), ([], []))
        self.assertEqual(len(warnings), 1)
        self.assertIn("cannot be read", warnings[0])
        self.assertNotIn("without the boss role", warnings[0])

    def test_a_dead_session_named_boss_is_ignored(self):
        me = self.session(101, "boss", self.role)
        dead = self.session(999, "boss")
        self.assertEqual(self.report(me, [me, dead]), ([], [], []))

    def test_where_names_the_tab_when_tmux_knows_the_pane(self):
        s = self.session(102, "boss")
        panes = [pane(index="4", name="coord", pane_id="%102")]
        self.assertIn("tab 4 (coord) in tmux session main",
                      boss.where(s, panes, holds=lambda pane_id, pid: True))
        self.assertIn("tmux main:@102.%102", boss.where(s, []))


class OwnSessionTests(unittest.TestCase):
    @staticmethod
    def every(session):
        return True

    def test_finds_the_session_above_the_shell(self):
        parents = {500: 400, 400: 300, 300: 1}
        sessions = [{"pid": 300, "sessionId": "me"}, {"pid": 77, "sessionId": "other"}]
        found = boss.own_session(sessions, 500, parent_of=parents.get, alive=self.every)
        self.assertEqual(found["sessionId"], "me")

    def test_a_stale_record_on_the_shells_pid_is_skipped(self):
        # After a reboot, the shell between this script and Claude Code can hold the pid of
        # a session that no longer runs.
        parents = {500: 400, 400: 300, 300: 1}
        sessions = [{"pid": 400, "sessionId": "stale"}, {"pid": 300, "sessionId": "me"}]
        found = boss.own_session(sessions, 500, parent_of=parents.get,
                                 alive=lambda s: s["sessionId"] != "stale")
        self.assertEqual(found["sessionId"], "me")

    def test_none_when_no_ancestor_has_a_record(self):
        parents = {500: 400, 400: 1}
        self.assertIsNone(boss.own_session([{"pid": 77}], 500, parent_of=parents.get,
                                           alive=self.every))
        self.assertIsNone(boss.own_session([{"pid": 77}], 500, parent_of=lambda pid: None,
                                           alive=self.every))

    def test_a_parent_loop_ends(self):
        self.assertIsNone(boss.own_session([], 500, parent_of=lambda pid: 500,
                                           alive=self.every))


class StartCommandTests(unittest.TestCase):
    def test_never_a_boss_found_on_the_path(self):
        # An alias is not on PATH, so a boss found there may be another program.
        with unittest.mock.patch.object(boss.shutil, "which", return_value="/opt/tools/boss"):
            self.assertIn("boss.py", boss.start_command())

    def test_otherwise_this_skills_own_start_command(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            cmd = boss.start_command()
        self.assertEqual(cmd, f"python3 {shlex.quote(str(boss.SKILL_DIR / 'boss.py'))} start")

    def test_it_carries_this_sessions_config_folder(self):
        # A new tab's shell may not have it: set by an alias, it is in this session alone.
        with tempfile.TemporaryDirectory() as tmp:
            config = os.path.realpath(os.path.join(tmp, "claude work"))
            with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config}):
                cmd = boss.start_command()
        self.assertEqual(cmd, f"CLAUDE_CONFIG_DIR={shlex.quote(config)} python3 "
                         f"{shlex.quote(str(boss.SKILL_DIR / 'boss.py'))} start")
        self.assertIn("'", cmd.split(" python3 ")[0], "a folder with a space is quoted")

    def test_claude_finds_a_skill_in_its_folders_and_nowhere_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            config = home / "work-config"
            with unittest.mock.patch.object(boss, "HOME", home), \
                    unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(config)}):
                self.assertTrue(boss.claude_finds_skill(config / "skills" / "boss"))
                self.assertTrue(boss.claude_finds_skill(home / ".claude" / "skills" / "boss"))
                self.assertFalse(boss.claude_finds_skill(home / "proj" / ".claude" / "skills" / "boss"))

    def test_the_launch_names_the_boss_and_loads_this_skills_role(self):
        self.assertEqual(boss.launch_command(),
                         ["claude", "-n", "boss", "--append-system-prompt-file",
                          str(boss.SKILL_DIR / "role.md"), "/boss"])

    @unittest.skipIf(os.name == "nt", "a link needs privileges there")
    def test_a_link_to_a_key_file_is_never_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "123.key"
            key.write_text(boss.ROLE_MARKER + "\n", encoding="utf-8")
            link = Path(tmp) / "role.md"
            link.symlink_to(key)
            self.assertFalse(boss.has_role(str(link)))

    def test_a_hard_link_to_a_key_file_is_never_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            sessions.mkdir()
            key = sessions / "123.key"
            key.write_text(boss.ROLE_MARKER + "\n", encoding="utf-8")
            link = Path(tmp) / "role.md"
            os.link(key, link)
            with unittest.mock.patch.object(boss, "sessions_dir", return_value=sessions):
                self.assertFalse(boss.has_role(str(link)))

    def test_a_key_file_that_vanishes_during_the_check_does_not_hide_the_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            role = Path(tmp) / "role.md"
            role.write_text(boss.ROLE_MARKER + "\n", encoding="utf-8")
            sessions = Path(tmp) / "sessions"
            sessions.mkdir()
            with unittest.mock.patch.object(boss, "sessions_dir", return_value=sessions), \
                    unittest.mock.patch.object(Path, "glob",
                                               return_value=[sessions / "gone.key"]):
                self.assertTrue(boss.has_role(str(role)))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs mkfifo")
    def test_a_named_pipe_is_not_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp) / "role.md"
            os.mkfifo(pipe)
            self.assertFalse(boss.has_role(str(pipe)))  # would block if opened

    def test_a_key_file_is_never_opened(self):
        with unittest.mock.patch.object(boss.Path, "read_text") as read:
            self.assertFalse(boss.has_role("/srv/cfg/sessions/123.key"))
            self.assertFalse(boss.has_role("/srv/cfg/sessions/123.KEY"))
        read.assert_not_called()

    def test_the_skill_folder_is_kept_as_installed_not_resolved(self):
        self.assertEqual(boss.SKILL_DIR, Path(boss.__file__).absolute().parent)

    def test_the_shipped_role_carries_the_marker_the_check_reads(self):
        self.assertTrue(boss.has_role(str(boss.SKILL_DIR / "role.md")))


class StartTests(StartCheckBase):
    """``cmd_start`` with exec, tmux, PATH and the session list replaced."""

    def run_start(self, sessions=(), tmux="/tmp/tmux-1/default,1,0", claude="/usr/bin/claude",
                  tmux_alive=True, tmux_says="%7", tty="/dev/pts/3", own_tty="/dev/pts/3",
                  finds=True):
        calls, err = [], []
        env = {"TMUX": tmux, "TMUX_PANE": "%7"} if tmux else {}
        tmux_answer = subprocess.CompletedProcess(["tmux"], 0 if tmux_alive else 1,
                                                  f"{tmux_says} {tty}\n" if tmux_alive else "", "")
        on_path = {"claude": claude, "tmux": "/usr/bin/tmux"}
        with unittest.mock.patch.dict(os.environ, env, clear=False), \
                unittest.mock.patch.object(boss.shutil, "which", side_effect=on_path.get), \
                unittest.mock.patch.object(boss, "run_tmux", return_value=tmux_answer), \
                unittest.mock.patch.object(boss, "own_tty", return_value=own_tty), \
                unittest.mock.patch.object(boss, "launch_argv",
                                           side_effect=lambda pid: self.argv.get(pid, [])), \
                unittest.mock.patch.object(boss, "panes_or_none", return_value=[]), \
                unittest.mock.patch.object(boss, "claude_finds_skill", return_value=finds), \
                unittest.mock.patch.object(boss, "HOME", self.root), \
                unittest.mock.patch.object(boss.os, "chdir") as chdir, \
                unittest.mock.patch("sys.stderr") as stderr:
            if not tmux:
                os.environ.pop("TMUX", None)
                os.environ.pop("TMUX_PANE", None)
            def execvp(f, a):
                calls.append((f, a))
                self.exec_config = os.environ.get("CLAUDE_CONFIG_DIR")
            code = boss.cmd_start(None, execvp=execvp,
                                  sessions=list(sessions), alive=alive)
        printed = "".join(c.args[0] for c in stderr.write.call_args_list)
        return code, calls, printed, chdir

    def test_starts_claude_named_boss_with_the_role_from_home(self):
        code, calls, _, chdir = self.run_start()
        self.assertEqual(code, 0)
        self.assertEqual(calls, [(os.path.abspath("/usr/bin/claude"), boss.launch_command())])
        chdir.assert_called_once_with(self.root)

    def test_refuses_a_copy_in_no_claude_skills_folder(self):
        # This test's copy is the repository's skills/boss, which no .claude folder holds.
        code, calls, printed, _ = self.run_start(finds=False)
        self.assertEqual((code, calls), (2, []))
        self.assertIn("/boss would not run", printed)

    def test_a_project_copy_is_loaded_with_add_dir(self):
        skill = self.root / "proj" / ".claude" / "skills" / "boss"
        skill.mkdir(parents=True)
        (skill / "role.md").write_text(self.role.read_text(encoding="utf-8"), encoding="utf-8")
        with unittest.mock.patch.object(boss, "SKILL_DIR", skill):
            code, calls, _, _ = self.run_start(finds=False)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][1], ["claude", "-n", "boss", "--add-dir", str(self.root / "proj"),
                                       "--append-system-prompt-file", str(skill / "role.md"),
                                       "/boss"])
        self.assertEqual(boss.role_file_of(calls[0][1], str(self.root)), str(skill / "role.md"))

    def test_refuses_outside_tmux(self):
        code, calls, printed, _ = self.run_start(tmux=None)
        self.assertEqual((code, calls), (2, []))
        self.assertIn("tmux", printed)

    def test_refuses_when_tmux_no_longer_answers(self):
        # A TMUX variable left over from a server that has gone.
        code, calls, printed, _ = self.run_start(tmux_alive=False)
        self.assertEqual((code, calls), (2, []))
        self.assertIn("tmux", printed)

    def test_refuses_when_tmux_does_not_know_this_pane(self):
        # A shell outside tmux that inherited TMUX and TMUX_PANE from a live server.
        code, calls, printed, _ = self.run_start(tmux_says="")
        self.assertEqual((code, calls), (2, []))
        self.assertIn("tmux", printed)

    def test_refuses_when_its_terminal_is_not_that_panes(self):
        # TMUX and TMUX_PANE inherited by a process in another terminal, or in none.
        for own in ("/dev/pts/9", None):
            code, calls, printed, _ = self.run_start(own_tty=own)
            self.assertEqual((code, calls), (2, []), own)

    def test_a_relative_config_folder_is_made_absolute_before_the_chdir(self):
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "cfg"}, clear=False):
            code, _, _, _ = self.run_start()
        self.assertEqual(code, 0)
        self.assertEqual(self.exec_config, os.path.realpath("cfg"))

    def test_a_relative_claude_on_path_is_made_absolute_before_the_chdir(self):
        code, calls, _, _ = self.run_start(claude="node_modules/.bin/claude")
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][0], os.path.abspath("node_modules/.bin/claude"))

    def test_names_the_oldest_of_two_running_bosses(self):
        # Listed newest first, as a folder listing can order them.
        newer = self.session(101, "boss", self.role, started=2000)
        older = self.session(102, "boss", self.role, started=1000)
        code, _, printed, _ = self.run_start(sessions=[newer, older])
        self.assertEqual(code, 1)
        self.assertIn("pid 102", printed)

    def test_refuses_while_a_boss_whose_role_file_is_gone_runs(self):
        running = self.session(102, "boss", self.root / "boss-v1-gone" / "role.md")
        code, calls, printed, _ = self.run_start(sessions=[running])
        self.assertEqual((code, calls), (1, []))
        self.assertIn("already running", printed)

    def test_refuses_without_claude(self):
        code, calls, printed, _ = self.run_start(claude=None)
        self.assertEqual((code, calls), (2, []))
        self.assertIn("claude is not on PATH", printed)

    def test_refuses_while_a_boss_is_running(self):
        running = self.session(102, "boss", self.role)
        code, calls, printed, _ = self.run_start(sessions=[running])
        self.assertEqual((code, calls), (1, []))
        self.assertIn("already running", printed)

    def test_a_session_named_boss_without_the_role_does_not_block_it(self):
        impostor = self.session(102, "boss")
        code, calls, _, _ = self.run_start(sessions=[impostor])
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)


class CheckStartCommandTests(StartCheckBase):
    """``cmd_check_start`` end to end, with the session lookup and process reads patched."""

    def run_check(self, me, sessions, which=None):
        patches = [
            unittest.mock.patch.object(boss, "read_sessions", return_value=sessions),
            unittest.mock.patch.object(boss, "own_session", return_value=me),
            unittest.mock.patch.object(boss, "launch_argv",
                                       side_effect=lambda pid: self.argv.get(pid, [])),
            unittest.mock.patch.object(boss, "session_alive", alive),
            unittest.mock.patch.object(boss, "panes_or_none", return_value=[]),
            unittest.mock.patch.object(boss.shutil, "which", side_effect=lambda n: which),
            unittest.mock.patch.object(boss, "HOME", self.root),
            unittest.mock.patch("sys.stdout"),
        ]
        for p in patches:
            out = p.start()
            self.addCleanup(p.stop)
        code = boss.cmd_check_start(None)
        return code, "".join(call.args[0] for call in out.write.call_args_list)

    def test_started_with_the_role_exits_0(self):
        me = self.session(101, "boss", self.role)
        code, printed = self.run_check(me, [me])
        self.assertEqual(code, 0)
        self.assertIn("was started as the boss, with " + str(self.role), printed)

    def test_started_without_it_names_the_skills_start_command(self):
        me = self.session(101, "docs")
        code, printed = self.run_check(me, [me])
        self.assertEqual(code, 1)
        self.assertIn("was not started as the boss", printed)
        self.assertIn("    python3 ", printed)
        self.assertIn(shlex.quote(str(boss.SKILL_DIR / "boss.py")) + " start", printed)

    def test_an_ordinary_session_is_not_told_to_exit(self):
        me = self.session(101, "docs")
        _, printed = self.run_check(me, [me])
        self.assertIn("\nStart the boss in a new tmux tab with:\n", printed)
        self.assertNotIn("Exit this session", printed)

    def test_a_session_holding_the_name_is_told_to_exit(self):
        me = self.session(101, "boss")
        _, printed = self.run_check(me, [me])
        self.assertIn("Exit this session, then start the boss in a new tmux tab with:", printed)

    def test_started_without_it_ignores_a_boss_on_the_path(self):
        me = self.session(101, "docs")
        code, printed = self.run_check(me, [me], which="/opt/tools/boss")
        self.assertEqual(code, 1)
        self.assertNotIn("\n    boss\n", printed)
        self.assertIn(boss.start_command(), printed)

    def test_a_missing_file_that_is_not_the_skills_role_does_not_count_from_ps(self):
        # ps output of a prompt that mentions the flag, naming a file that never existed.
        me = self.session(101, "docs")
        other = self.session(102, "boss", self.root / "never" / "notes.md")
        with unittest.mock.patch.object(boss, "exact_argv", return_value=False):
            code, printed = self.run_check(me, [me, other])
        self.assertEqual(code, 1)
        self.assertNotIn("The boss is already running", printed)

    def test_any_missing_role_file_counts_from_proc(self):
        # /proc keeps argument boundaries, so the flag was real and the file was loaded.
        me = self.session(101, "docs")
        other = self.session(102, "boss", self.root / "moved" / "boss.md")
        with unittest.mock.patch.object(boss, "exact_argv", return_value=True):
            code, printed = self.run_check(me, [me, other])
        self.assertEqual(code, 1)
        self.assertIn("The boss is already running", printed)

    def test_a_boss_whose_role_file_was_removed_passes_its_own_check(self):
        # Its rules were loaded at launch; the skill's system-prompt check confirms them.
        gone = self.root / "old-install" / "role.md"
        me = self.session(101, "boss", gone)
        code, printed = self.run_check(me, [me])
        self.assertEqual(code, 0, printed)

    def test_a_running_boss_whose_role_file_is_gone_still_counts(self):
        me = self.session(101, "docs")
        real = self.session(102, "boss", self.root / "boss-v1-gone" / "role.md")
        code, printed = self.run_check(me, [me, real])
        self.assertEqual(code, 1)
        self.assertIn("The boss is already running", printed)

    def test_with_a_boss_already_running_it_points_at_that_tab(self):
        me = self.session(101, "docs")
        real = self.session(102, "boss", self.role)
        code, printed = self.run_check(me, [me, real])
        self.assertEqual(code, 1)
        self.assertIn("The boss is already running", printed)
        self.assertNotIn("the boss in a new tmux tab", printed)

    def test_an_impostor_is_reported_by_the_real_boss(self):
        me = self.session(101, "boss", self.role)
        impostor = self.session(102, "boss")
        code, printed = self.run_check(me, [me, impostor])
        self.assertEqual(code, 0)
        self.assertIn("warning: Another session holds the messaging name boss", printed)

    def test_a_session_it_cannot_find_exits_3_and_still_names_the_command(self):
        code, printed = self.run_check(None, [])
        self.assertEqual(code, 3)
        self.assertIn("cannot tell how this session was started", printed)
        self.assertIn(boss.start_command(), printed)

    def test_a_session_it_cannot_find_still_points_at_a_running_boss(self):
        real = self.session(102, "boss", self.role)
        code, printed = self.run_check(None, [real])
        self.assertEqual(code, 1)
        self.assertIn("The boss is already running", printed)

    def test_an_unreadable_command_line_with_the_boss_name_exits_3(self):
        me = self.session(101, "boss", self.role)
        self.argv[101] = []
        code, printed = self.run_check(me, [me])
        self.assertEqual(code, 3)
        self.assertIn("cannot read the command line", printed)
        self.assertIn(boss.start_command(), printed)

    def test_an_unreadable_command_line_with_another_name_still_fails(self):
        me = self.session(101, "docs", self.role)
        self.argv[101] = []
        code, printed = self.run_check(me, [me])
        self.assertEqual(code, 1)
        self.assertIn("not 'boss'", printed)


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
