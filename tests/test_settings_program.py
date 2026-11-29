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
    import json, os, sys, time
    with open(os.environ["FAKE_RECORD"], "w") as fh:
        json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd()}}, fh)
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    sys.stdout.write(os.environ.get("FAKE_OUT", "done\\n"))
    sys.stderr.write(os.environ.get("FAKE_ERR", ""))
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
        self.saved = {k: os.environ.get(k) for k in ("CORTEX_CONFIG", "FAKE_RECORD", "FAKE_SLEEP", "FAKE_OUT",
                                                     "FAKE_ERR", "FAKE_RC")}
        os.environ.update(CORTEX_CONFIG=self.config, FAKE_RECORD=self.record)
        for k in ("FAKE_SLEEP", "FAKE_OUT", "FAKE_ERR", "FAKE_RC"):
            os.environ.pop(k, None)
        self.configure(self.prog)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def configure(self, value):
        with open(self.config, "w") as fh:
            json.dump({"auto_learn": True, "settings_program": value}, fh)

    def recorded(self):
        with open(self.record) as fh:
            return json.load(fh)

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
