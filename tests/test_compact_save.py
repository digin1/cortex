"""The project name the session-end extractors are given: compact_save.sh's prompt line and learn.sh's instruction.

Both name the repo (the main checkout's for a linked worktree), else the folder, exactly as written. For
compact_save.sh a stand-in `claude` on PATH captures each prompt and answers nothing, and a stand-in chromadb that
refuses to import keeps the helper scripts away from any real memory store, so nothing is stored, created or read.
learn.sh only prints its instructions.
"""
import json
import os
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# learn.sh first checks that the MCP libraries import; with HOME moved for the test, Python must still find the user's
# own site-packages
_USER_BASE = subprocess.run(["/usr/bin/python3", "-c", "import site; print(site.getuserbase())"],
                            capture_output=True, text=True).stdout.strip()

TURNS = (("user", "please fix the parser in this folder, the literal word PROJECT_PLACEHOLDER must reach the "
                  "extractor unchanged"),
         ("assistant", "I fixed the parser and added a test for the empty input case."),
         ("user", "thanks, now update the readme with the new option"),
         ("assistant", "The readme now documents the option and its default value."))


# git for test fixtures, with no global or system config (a developer's signing or hooks setting must not apply)
# (and a HOME with no config in it, since git before 2.32 ignores GIT_CONFIG_GLOBAL)
_NO_GIT_HOME = os.path.join(tempfile.gettempdir(), "cortex-tests-no-git-config")
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", HOME=_NO_GIT_HOME,
               XDG_CONFIG_HOME=_NO_GIT_HOME)


def _transcript(d):
    path = os.path.join(d, "t.jsonl")
    with open(path, "w") as f:
        for role, text in TURNS:
            f.write(json.dumps({"type": role, "message": {"role": role, "content": text}}) + "\n")
    return path


def _git_repo_with_worktree(d):
    git = lambda *a: subprocess.run(["git", *a], capture_output=True, check=True, env=GIT_ENV)
    repo = os.path.join(d, "shop-main")
    git("init", "-q", repo)
    git("-C", repo, "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i")
    worktree = os.path.join(d, "feature-x")
    git("-C", repo, "worktree", "add", "-q", worktree)
    os.makedirs(os.path.join(repo, "sub"))
    return repo, worktree


class CompactSavePromptTests(unittest.TestCase):

    def _extraction_prompt(self, d, cwd):
        capture = os.path.join(d, "captured-" + str(len(os.listdir(d))))
        os.makedirs(capture)
        stub = os.path.join(d, "bin")
        if not os.path.isdir(stub):
            os.makedirs(stub)
            with open(os.path.join(stub, "claude"), "w") as f:
                f.write('#!/bin/sh\ncat > "$(mktemp -p "$CAPTURE_DIR" prompt.XXXXXX)"\n')
            os.chmod(os.path.join(stub, "claude"), 0o755)
            fake = os.path.join(d, "fake-store", "chromadb")
            os.makedirs(fake)
            with open(os.path.join(fake, "__init__.py"), "w") as f:
                f.write('raise ImportError("stand-in: no memory store in this test")\n')
            os.makedirs(os.path.join(d, "home", ".claude"), exist_ok=True)
        env = dict(os.environ, PATH=stub + os.pathsep + os.environ["PATH"], ANTHROPIC_API_KEY="stand-in",
                   PYTHONPATH=os.path.join(d, "fake-store"), HOME=os.path.join(d, "home"), CAPTURE_DIR=capture)
        subprocess.run(["bash", os.path.join(ROOT, "compact_save.sh")],
                       input=json.dumps({"transcript_path": _transcript(d), "cwd": cwd}),
                       env=env, capture_output=True, text=True, timeout=120)
        prompts = []
        for name in os.listdir(capture):
            with open(os.path.join(capture, name)) as f:
                prompts.append(f.read())
        extraction = [p for p in prompts if "memory extraction system" in p]
        self.assertEqual(len(extraction), 1, "the extraction prompt was not captured")
        return extraction[0]

    def _project(self, prompt):
        line = next(l for l in prompt.splitlines() if l.startswith("Current project (a JSON string): "))
        return json.loads(line.split(": ", 1)[1])

    def test_project_name_goes_in_exactly_and_the_conversation_is_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            for folder in ("R&D", "R&D\n"):
                cwd = os.path.join(d, folder)
                os.makedirs(cwd)
                prompt = self._extraction_prompt(d, cwd)
                with self.subTest(folder=repr(folder)):
                    self.assertEqual(self._project(prompt), folder)
                    self.assertIn("the literal word PROJECT_PLACEHOLDER must reach", prompt)

    def test_a_worktree_or_subfolder_is_named_after_the_repo(self):
        with tempfile.TemporaryDirectory() as d:
            repo, worktree = _git_repo_with_worktree(d)
            for cwd in (worktree, os.path.join(repo, "sub")):
                with self.subTest(cwd=os.path.basename(cwd)):
                    self.assertEqual(self._project(self._extraction_prompt(d, cwd)), "shop-main")

    def test_a_repo_a_plan_could_not_be_named_after_lends_the_folder_name(self):
        # a dotfiles repo at home (its name is the login) and a dot-folder repo such as ~/.claude: the memory takes
        # the folder's own name, as before, not one every session below them would match
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "home", "notes"))          # the test's HOME, made a repo below
            subprocess.run(["git", "init", "-q", os.path.join(d, "home")], capture_output=True, check=True,
                           env=GIT_ENV)
            dot = os.path.join(d, "x", ".claude")
            os.makedirs(os.path.join(dot, "scripts"))
            subprocess.run(["git", "init", "-q", dot], capture_output=True, check=True, env=GIT_ENV)
            for cwd, expected in ((os.path.join(d, "home", "notes"), "notes"), (os.path.join(dot, "scripts"), "scripts")):
                with self.subTest(expected=expected):
                    self.assertEqual(self._project(self._extraction_prompt(d, cwd)), expected)


class LearnProjectTests(unittest.TestCase):

    def _learn(self, d, cwd, home):
        p = subprocess.run(["bash", os.path.join(ROOT, "learn.sh")],
                           input=json.dumps({"transcript_path": _transcript(d), "cwd": cwd}),
                           env=dict(os.environ, HOME=home, PYTHONUSERBASE=_USER_BASE),
                           capture_output=True, text=True, timeout=60)
        self.assertTrue(p.stdout.strip(), "learn.sh printed nothing: " + p.stderr[-300:])
        message = json.loads(p.stdout)["systemMessage"]
        value, _ = json.JSONDecoder().raw_decode(message.split("set project=", 1)[1])
        return value

    def test_dotfile_repos_lend_the_folder_name_and_odd_names_stay_exact(self):
        with tempfile.TemporaryDirectory() as d:
            home = os.path.join(d, "home")
            os.makedirs(os.path.join(home, "notes"))
            os.makedirs(os.path.join(home, ".claude"))
            subprocess.run(["git", "init", "-q", home], capture_output=True, check=True, env=GIT_ENV)
            self.assertEqual(self._learn(d, os.path.join(home, "notes"), home), "notes")
            odd = os.path.join(d, 'shop"api\nx')
            os.makedirs(os.path.join(odd, "sub"))
            subprocess.run(["git", "init", "-q", odd], capture_output=True, check=True, env=GIT_ENV)
            self.assertEqual(self._learn(d, os.path.join(odd, "sub"), home), 'shop"api\nx')

    def test_a_subfolder_or_worktree_is_named_after_the_repo(self):
        with tempfile.TemporaryDirectory() as d:
            repo, worktree = _git_repo_with_worktree(d)
            home = os.path.join(d, "home")
            os.makedirs(os.path.join(home, ".claude"))
            for cwd in (os.path.join(repo, "sub"), worktree):
                p = subprocess.run(["bash", os.path.join(ROOT, "learn.sh")],
                                   input=json.dumps({"transcript_path": _transcript(d), "cwd": cwd}),
                                   env=dict(os.environ, HOME=home, PYTHONUSERBASE=_USER_BASE),
                                   capture_output=True, text=True, timeout=60)
                with self.subTest(cwd=os.path.basename(cwd)):
                    self.assertTrue(p.stdout.strip(), "learn.sh printed nothing: " + p.stderr[-300:])
                    self.assertIn('set project="shop-main"', json.loads(p.stdout)["systemMessage"])


if __name__ == "__main__":
    unittest.main()
