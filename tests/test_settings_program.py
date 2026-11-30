"""Tests for lib/settings_program.py: cortex's generic bridge to a settings program the user names in its config.
A fake program in a temporary folder records how it was run; CORTEX_CONFIG points at a throwaway config file.

Run: cd ~/.claude/skills/cortex && LD_LIBRARY_PATH="" python3 -m pytest tests/test_settings_program.py -q -p no:qt
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import settings_program as sp  # noqa: E402

FAKE = textwrap.dedent('''\
    #!{python}
    import json, os, signal, subprocess, sys, time
    def _term(*_):
        open(os.environ["FAKE_RECORD"] + ".term", "w").write("TERM")
        if os.environ.get("FAKE_TERM_BAD_BYTES"):       # half a UTF-8 character on its way out
            sys.stderr.buffer.write(b"\\xc3")
            sys.stderr.flush()
        if not os.environ.get("FAKE_IGNORE_TERM"):
            sys.exit(0)
    signal.signal(signal.SIGTERM, _term)
    child = None
    if os.environ.get("FAKE_CHILD"):             # a child that ignores TERM and keeps the program's output pipe open,
        quiet = os.environ.get("FAKE_CHILD_IO") == "devnull"      # or one with its output elsewhere,
        leave = "os.setsid(); " if os.environ.get("FAKE_CHILD_SETSID") else ""   # or one that left the group
        child = subprocess.Popen([sys.executable, "-c", "import os, signal, time; " + leave + "signal.signal("
                                  "signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"],
                                 stdout=subprocess.DEVNULL if quiet else None, stderr=subprocess.DEVNULL if quiet else None)
    with open(os.environ["FAKE_RECORD"], "w") as fh:
        json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid(),
                   "child": child.pid if child else None}}, fh)
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    sys.stdout.write(os.environ.get("FAKE_OUT", "done\\n"))
    sys.stderr.write(os.environ.get("FAKE_ERR", ""))
    if os.environ.get("FAKE_BAD_BYTES"):          # a byte that is not text, after the answer, on stdout or stderr
        sys.stdout.flush()
        sys.stderr.flush()
        getattr(sys, os.environ["FAKE_BAD_BYTES"]).buffer.write(b"more \\xff\\n")
    sys.exit(int(os.environ.get("FAKE_RC", "0")))
''')


class SettingsProgramTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.prog = os.path.join(self.tmp, "settings-prog")
        with open(self.prog, "w") as fh:
            fh.write(FAKE.format(python=sys.executable))
        os.chmod(self.prog, os.stat(self.prog).st_mode | stat.S_IXUSR)
        self.record = os.path.join(self.tmp, "record.json")
        self.config = os.path.join(self.tmp, "cortex_config.json")
        fakes = ("FAKE_SLEEP", "FAKE_OUT", "FAKE_ERR", "FAKE_RC", "FAKE_IGNORE_TERM", "FAKE_CHILD", "FAKE_CHILD_IO",
                 "FAKE_CHILD_SETSID", "FAKE_TERM_BAD_BYTES", "FAKE_BAD_BYTES")
        self.saved = {k: os.environ.get(k) for k in ("CORTEX_CONFIG", "FAKE_RECORD") + fakes}
        os.environ.update(CORTEX_CONFIG=self.config, FAKE_RECORD=self.record)
        for k in fakes:
            os.environ.pop(k, None)
        self.configure(self.prog)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def configure(self, value, **more):
        with open(self.config, "w") as fh:
            json.dump(dict({"auto_learn": True, "settings_program": value}, **more), fh)

    def recorded(self):
        with open(self.record) as fh:
            return json.load(fh)

    def gone(self, pid):
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.1)
        return False

    # ---- review round 2 (2026-11-29) ----
    def test_a_hung_change_gets_term_before_kill(self):
        os.environ["FAKE_SLEEP"] = "30"
        old, sp.CHANGE_TIMEOUT_S = sp.CHANGE_TIMEOUT_S, 1
        try:
            self.assertIn("did not answer", sp.change("group.choice", "value-x", "use it"))
        finally:
            sp.CHANGE_TIMEOUT_S = old
        self.assertTrue(os.path.exists(self.record + ".term"))       # kill() alone leaves no mark

    def test_a_program_that_ignores_term_is_killed_after_the_grace(self):
        os.environ.update(FAKE_SLEEP="60", FAKE_IGNORE_TERM="1")
        old = (sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S)
        sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = 1, 1
        try:
            t0 = time.monotonic()
            self.assertIn("did not answer", sp.change("group.choice", "value-x", "use it"))
            self.assertLess(time.monotonic() - t0, 8)
        finally:
            sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = old
        self.assertTrue(self.gone(self.recorded()["pid"]))

    def test_a_child_holding_the_output_pipe_does_not_block_the_answer(self):
        """The program dies on TERM, but a child it started keeps its output pipe open: the answer still comes
        within the deadline and the grace, and the child is stopped with the program's group (review round 2)."""
        os.environ.update(FAKE_SLEEP="60", FAKE_CHILD="1")
        old = (sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S)
        sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = 1, 1
        try:
            t0 = time.monotonic()
            self.assertIn("did not answer", sp.change("group.choice", "value-x", "use it"))
            self.assertLess(time.monotonic() - t0, 8)
        finally:
            sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = old
        self.assertTrue(self.gone(self.recorded()["child"]))

    # ---- review round 3 (2026-11-29) ----
    def test_a_child_left_in_the_group_is_stopped_when_the_program_goes_on_term(self):
        """The program leaves on TERM within the grace, but a child it started (its output elsewhere) ignores TERM:
        the whole group is still stopped (it used to be stopped only when the program outlived the grace)."""
        os.environ.update(FAKE_SLEEP="60", FAKE_CHILD="1", FAKE_CHILD_IO="devnull")
        old = (sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S)
        sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = 1, 2
        try:
            self.assertIn("did not answer", sp.change("group.choice", "value-x", "use it"))
        finally:
            sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = old
        self.assertTrue(os.path.exists(self.record + ".term"))
        child = self.recorded()["child"]
        if not self.gone(child):
            os.kill(child, 9)
            self.fail("the child left in the program's group outlived the stop")

    # ---- review round 4 (2026-11-29) ----
    def test_output_that_is_not_text_while_the_program_stops_still_gets_an_answer(self):
        """Review round 4: a program that wrote half a UTF-8 character as it left on TERM made the stop's read
        of its output raise, so the tool failed and the program's group was never stopped."""
        os.environ.update(FAKE_SLEEP="60", FAKE_CHILD="1", FAKE_CHILD_IO="devnull", FAKE_TERM_BAD_BYTES="1")
        old = (sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S)
        sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = 1, 2
        try:
            self.assertIn("did not answer", sp.change("group.choice", "value-x", "use it"))
        finally:                        # the child goes whatever the result, so a failing run leaves nothing behind
            sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = old
            child = self.recorded()["child"]
            left = not self.gone(child)
            if left:
                os.kill(child, 9)
        self.assertFalse(left, "the child left in the program's group outlived the stop")

    def test_a_child_that_left_the_group_cannot_hold_the_answer(self):
        """A child that left the program's group keeps the output pipes open: the group stop cannot reach it, and the
        answer still comes within the deadline and the grace (the wait for the pipes is bounded)."""
        os.environ.update(FAKE_SLEEP="60", FAKE_CHILD="1", FAKE_CHILD_SETSID="1")
        old = (sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S)
        sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = 1, 1
        try:
            t0 = time.monotonic()
            self.assertIn("did not answer", sp.change("group.choice", "value-x", "use it"))
            self.assertLess(time.monotonic() - t0, 8)
        finally:
            sp.CHANGE_TIMEOUT_S, sp.STOP_GRACE_S = old
            try:
                os.kill(self.recorded()["child"], 9)
            except (OSError, ValueError, KeyError):
                pass

    def test_the_change_deadline_can_be_set_in_the_config(self):
        """A program that tries values before saving them may need longer than the default: the user sets the
        deadline next to the program's name (review round 2)."""
        self.configure(self.prog, settings_change_timeout_s=2)
        os.environ["FAKE_SLEEP"] = "1.2"
        old, sp.CHANGE_TIMEOUT_S = sp.CHANGE_TIMEOUT_S, 1
        try:
            self.assertNotIn("did not answer", sp.change("group.choice", "value-x", "use it"))
            for bad in ("abc", 0, -5, 99999, True):
                self.configure(self.prog, settings_change_timeout_s=bad)
                self.assertEqual(sp.change_timeout(), 1)
        finally:
            sp.CHANGE_TIMEOUT_S = old

    def _hook(self, prompt, **env):
        import subprocess
        home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(home, ".claude", "skills"), exist_ok=True)
        link = os.path.join(home, ".claude", "skills", "cortex")
        if not os.path.exists(link):
            os.symlink(ROOT, link)                       # recall.sh finds lib/ under ~/.claude/skills/cortex
        os.environ["FAKE_OUT"] = "group on, value-x\n"
        p = subprocess.run(["bash", os.path.join(ROOT, "recall.sh")],
                           input=json.dumps({"prompt": prompt, "transcript_path": "", "cwd": self.tmp}),
                           env=dict(os.environ, HOME=home, **env), capture_output=True, text=True, timeout=60)
        return p

    def test_the_hook_shows_the_settings_line_on_a_short_first_prompt(self):
        p = self._hook("hi")
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[cortex] Settings: group on, value-x", ctx)

    def test_the_hook_shows_the_settings_line_when_the_store_cannot_be_loaded(self):
        """The memory store's library fails to import: the first prompt still gets the settings line (review round
        2). A stand-in chromadb that fails is put first on the path; the real store is never reached."""
        fake = os.path.join(self.tmp, "no-store", "chromadb")
        os.makedirs(fake)
        with open(os.path.join(fake, "__init__.py"), "w") as fh:
            fh.write("raise ImportError('a stand-in that fails, for this test')\n")
        p = self._hook("please show me the settings", PYTHONPATH=os.path.dirname(fake))
        self.assertTrue(p.stdout.strip(), "the hook printed nothing")
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[cortex] Settings: group on, value-x", ctx)

    def recorded(self):
        with open(self.record) as fh:
            return json.load(fh)

    # ---- review round 3: a store that is reachable but answers nothing usable ----
    STANDIN = textwrap.dedent('''\
        MODE = %r
        class _Col:
            def count(self):
                return 1
            def get(self, include=None):
                docs = "documents" in (include or [])
                if MODE == "read-fails" and docs or MODE == "scan-fails" and not docs:
                    raise RuntimeError("a stand-in store that fails, for this test")
                if MODE == "empty":
                    return {"ids": [], "documents": [], "metadatas": []}
                if MODE == "interrupt" and docs:
                    raise KeyboardInterrupt
                if MODE == "no-meta":
                    return {"ids": ["m0", "m1"], "documents": ["a memory saved with no metadata", "a rule kept for this test"],
                            "metadatas": [None, {"type": "feedback"}]}
                if MODE == "odd-shape" and docs:
                    return {"ids": ["m1"], "documents": [], "metadatas": []}
                return {"ids": ["m1"], "documents": [None if MODE == "no-text" else "a rule kept for this test"],
                        "metadatas": [{"type": "feedback"}]}
            queried = 0
            def query(self, **kw):
                _Col.queried += 1
                if MODE == "interrupt-query" and _Col.queried == 1:   # the first query only: the ranking step's
                    raise KeyboardInterrupt
                raise RuntimeError("a stand-in")
        class _Client:
            def heartbeat(self):
                return 1
            def get_or_create_collection(self, **kw):
                return _Col()
        def HttpClient(**kw):
            return _Client()
        def PersistentClient(**kw):
            return _Client()
        ''')

    def _standin_run(self, mode):
        """The hook on a first prompt with a stand-in chromadb first on the path (the real store is never reached; the
        legacy collection name keeps the embedding service out of it)."""
        pkg = os.path.join(self.tmp, "standin-" + mode, "chromadb")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "__init__.py"), "w") as fh:
            fh.write(self.STANDIN % mode)
        return self._hook("please show me the settings", PYTHONPATH=os.path.dirname(pkg),
                          CORTEX_COLLECTION="claude_memories")

    def _standin_hook(self, mode):
        p = self._standin_run(mode)
        self.assertTrue(p.stdout.strip(), "the hook printed nothing")
        return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_the_hook_shows_the_settings_line_alone_when_nothing_else_qualifies(self):
        self.assertIn("[cortex] Settings: group on, value-x", self._standin_hook("empty"))

    def test_the_hook_shows_the_settings_line_when_the_memories_cannot_be_read(self):
        self.assertIn("[cortex] Settings: group on, value-x", self._standin_hook("read-fails"))

    def test_the_hook_shows_the_settings_line_when_the_project_scan_fails(self):
        self.assertIn("[cortex] Settings: group on, value-x", self._standin_hook("scan-fails"))

    def test_a_memory_with_no_text_does_not_cost_the_first_prompt_its_context(self):
        ctx = self._standin_hook("no-text")
        self.assertIn("[cortex] Settings: group on, value-x", ctx)
        self.assertIn("m1", ctx)

    def test_an_activity_file_that_cannot_be_written_does_not_cost_the_context(self):
        os.makedirs(os.path.join(self.tmp, "home", ".claude", ".cortex_activity"))   # a folder where the file goes
        ctx = self._standin_hook("one")
        self.assertIn("[cortex] Settings: group on, value-x", ctx)
        self.assertIn("a rule kept for this test", ctx)

    def test_a_store_answer_of_an_odd_shape_still_shows_the_settings_line(self):
        self.assertIn("[cortex] Settings: group on, value-x", self._standin_hook("odd-shape"))

    # ---- review round 4 ----
    def test_a_memory_with_no_metadata_does_not_cost_the_first_prompt_its_context(self):
        """Review round 4: the project scan read a memory's metadata unguarded, so one memory
        saved without any cost the first prompt every other memory."""
        ctx = self._standin_hook("no-meta")
        self.assertIn("[cortex] Settings: group on, value-x", ctx)
        self.assertIn("a rule kept for this test", ctx)

    def test_an_unexpected_error_with_no_settings_line_to_show_is_not_hidden(self):
        """Review round 4: with no settings program configured there is nothing to show instead, so the hook
        fails as it did before the settings line existed (an empty answer with exit 0 hid the error)."""
        self.configure("")
        p = self._standin_run("odd-shape")
        self.assertEqual(p.stdout.strip(), "")
        self.assertNotEqual(p.returncode, 0)

    def test_an_interrupt_on_the_first_prompt_is_not_turned_into_an_answer(self):
        """Review round 4: an interrupt (KeyboardInterrupt) is a stop, not an error to show the settings
        line for: the hook ends as interrupted, with no answer."""
        p = self._standin_run("interrupt")
        self.assertNotIn("Settings:", p.stdout)
        self.assertNotEqual(p.returncode, 0)

    def test_an_interrupt_while_the_first_prompt_is_ranked_is_not_turned_into_an_answer(self):
        """Review round 5: the ranking step's bare except caught KeyboardInterrupt too, so an interrupt there
        still ended in an answer with the settings line."""
        p = self._standin_run("interrupt-query")
        self.assertNotIn("Settings:", p.stdout)
        self.assertNotEqual(p.returncode, 0)

    def test_show_runs_the_configured_program(self):
        os.environ["FAKE_OUT"] = "group.choice  value-x  global\n"
        self.assertEqual(sp.show(), "group.choice  value-x  global")
        self.assertEqual(self.recorded()["argv"], ["show"])
        sp.show("proj-x")
        self.assertEqual(self.recorded()["argv"], ["show", "--project", "proj-x"])

    def test_change_passes_the_words_and_the_client_as_arguments(self):
        said = 'Use "value-x" from now on\nplease -x'
        out = sp.change("group.choice", "value-x", said, "", "Claude-Code")
        self.assertEqual(out, "done")
        self.assertEqual(self.recorded()["argv"],
                         ["set", "group.choice", "value-x", "--by", "claude-code", "--words", said])
        sp.change("group.level", "high", "for this project use high", "proj-x", "opencode")
        self.assertEqual(self.recorded()["argv"], ["set", "group.level", "high", "--project", "proj-x",
                                                   "--by", "opencode", "--words", "for this project use high"])

    def test_a_change_without_the_users_words_is_refused_before_the_program_runs(self):
        for words in ("", "   ", None):
            out = sp.change("group.choice", "value-x", words, "", "claude-code")
            self.assertIn("own words", out)
        self.assertFalse(os.path.exists(self.record))

    def test_an_odd_client_name_becomes_model(self):
        sp.change("group.choice", "value-x", "use it", "", "weird name!")
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--by") + 1], "model")

    def test_no_program_configured_says_so(self):
        os.unlink(self.config)
        self.assertIn("No settings program is configured", sp.show())
        self.assertIn("No settings program is configured", sp.change("a.b", "c", "use c"))
        self.configure("relative/prog")
        self.assertIn("full path", sp.show())
        self.configure(os.path.join(self.tmp, "absent"))
        self.assertIn("full path", sp.show())
        self.assertFalse(os.path.exists(self.record))

    def test_a_refusal_is_said_with_the_programs_reason(self):
        os.environ.update(FAKE_RC="1", FAKE_OUT="", FAKE_ERR="Not saved: it did not answer OK.\n")
        out = sp.change("group.choice", "value-x", "use value-x")
        self.assertTrue(out.startswith("Not changed (exit 1)"), out)
        self.assertIn("did not answer OK", out)

    def test_a_hanging_program_is_stopped(self):
        os.environ["FAKE_SLEEP"] = "30"
        old = sp.SHOW_TIMEOUT_S
        sp.SHOW_TIMEOUT_S = 1
        try:
            t0 = time.monotonic()
            out = sp.show()
        finally:
            sp.SHOW_TIMEOUT_S = old
        self.assertIn("did not answer", out)
        self.assertLess(time.monotonic() - t0, 15)

    def test_the_summary_is_the_programs_first_line_or_nothing(self):
        os.environ["FAKE_OUT"] = "Settings: group on, value-x\nmore\n"
        self.assertEqual(sp.summary(), "Settings: group on, value-x")
        self.assertEqual(self.recorded()["argv"], ["--summary"])
        os.environ["FAKE_RC"] = "2"
        self.assertIsNone(sp.summary())
        os.unlink(self.config)
        self.assertIsNone(sp.summary())

    def test_the_program_runs_in_the_folder_given(self):
        sp.show(cwd=self.tmp)
        self.assertEqual(os.path.realpath(self.recorded()["cwd"]), os.path.realpath(self.tmp))


    # ---- review round 1 (2026-11-29) ----

    def test_a_byte_that_is_not_text_does_not_cost_the_first_prompt_its_settings_line(self):
        """Review round 5: the summary was read as strict text, so one stray byte on stdout or stderr lost the line."""
        self.configure(self.prog)
        os.environ["FAKE_OUT"] = "group on, value-x\n"
        for where in ("stdout", "stderr"):
            with self.subTest(where=where):
                os.environ["FAKE_BAD_BYTES"] = where
                self.assertIn("group on, value-x", sp.first_prompt_line() or "")

    def test_the_first_prompt_line_is_the_summary_with_how_to_use_it(self):
        os.environ["FAKE_OUT"] = "Settings: group on, value-x\n"
        line = sp.first_prompt_line()
        self.assertTrue(line.startswith("[cortex] Settings: Settings: group on, value-x"), line)
        self.assertIn("settings_change only on the user's own words", line)
        os.unlink(self.config)
        self.assertIsNone(sp.first_prompt_line())

    def test_a_hung_change_is_stopped_with_a_term_first(self):
        os.environ["FAKE_SLEEP"] = "30"
        old = sp.CHANGE_TIMEOUT_S
        sp.CHANGE_TIMEOUT_S = 1
        try:
            t0 = time.monotonic()
            out = sp.change("group.choice", "value-x", "use it")
        finally:
            sp.CHANGE_TIMEOUT_S = old
        self.assertIn("did not answer", out)
        self.assertLess(time.monotonic() - t0, 15)

    def test_the_mcp_tool_passes_the_clients_name(self):
        import importlib.util
        import types
        spec = importlib.util.spec_from_file_location("cortex_mcp_server", os.path.join(ROOT, "mcp_server.py"))
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        ctx = types.SimpleNamespace(session=types.SimpleNamespace(client_params=types.SimpleNamespace(
            clientInfo=types.SimpleNamespace(name="Opencode"))))
        tool = getattr(server.settings_change, "fn", server.settings_change)
        tool("group.choice", "value-x", "use value-x", "", ctx)
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--by") + 1], "opencode")
        tool("group.choice", "value-y", "use value-y", "", None)
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--by") + 1], "model")


if __name__ == "__main__":
    unittest.main()
