"""Rule memories on a session's first prompt (recall.sh, owner decision 2026-11-29).

Rule memories (types user, feedback, preferences) that are untagged, tagged "global" or tagged for the current
project are always included, as before. One tagged for ANOTHER project is included only on a close match to the
prompt (cosine distance under 0.40, or 0.48 for a "do you remember" prompt), measured by a query of rule memories
alone so other kinds of memory cannot crowd it out. Before this, every rule memory was included in every project.
CORTEX_RECALL_SCOPE_RULES=0 turns the gate off.

Since 2026-11-30 the rules take at most about 60% of the first prompt's budget (CORTEX_RECALL_RULE_SHARE) while the
current project's context and references wait; what those do not need goes back to the rules.

The hook runs for real against a stand-in chromadb first on the path, so the real store is never reached.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

STANDIN = textwrap.dedent('''\
    import json, os
    BULK = int(os.environ.get("STANDIN_BULK") or 0)      # long untagged rules first in get order: they fill the budget
    MEMS = [("m_bulk_%d" % i, "feedback", "", "a long untagged rule " + "x" * 600) for i in range(BULK)] + [
        ("m_untagged", "feedback", "", "an untagged rule"),
        ("m_profile", "user", "", "who the owner is: far from any prompt, so not among the rule-only query's hits"),
        ("m_global", "feedback", "global", "a rule tagged global"),
        ("m_here", "feedback", "proj-here", "a rule of the current project"),
        ("m_far", "feedback", "proj-other", "a rule of another project, far from the prompt"),
        ("m_close", "preferences", "proj-third", "a preference of another project, close to the prompt"),
        ("m_userfar", "user", "proj-other", "a profile line tagged for another project"),
        ("m_ref_other", "reference", "proj-other", "a reference of another project"),
    ]
    PROJ = int(os.environ.get("STANDIN_PROJ_MEMS") or 0)  # current-project context memories (tier 1)
    MEMS += [("m_proj_%d" % i, "project", "proj-here", "a decision of the current project " + "y" * 600) for i in range(PROJ)]
    PROJ_REFS = int(os.environ.get("STANDIN_PROJ_REFS") or 0)   # current-project references (tier 2)
    MEMS += [("m_pref_%d" % i, "reference", "proj-here", "a reference of the current project " + "z" * 600)
             for i in range(PROJ_REFS)]
    FILL = int(os.environ.get("STANDIN_FILL") or 0)    # one more untagged rule of this many characters, after the bulk
    if FILL:
        MEMS.append(("m_fill", "feedback", "", "f" * FILL))
    if os.environ.get("STANDIN_NO_OTHER"):      # a store with no rule tagged for another project
        MEMS = [m for m in MEMS if m[2] not in ("proj-other", "proj-third")]
    # the distances the rule-only query answers; a rule missing here is not among its hits
    DIST = json.loads(os.environ.get("STANDIN_DIST") or
                      '{"m_untagged": 0.05, "m_global": 0.1, "m_here": 0.15, "m_close": 0.2, "m_far": 0.9}')
    GENERAL = json.loads(os.environ.get("STANDIN_GENERAL_DIST") or "{}")   # rules among the general query's top hits
    class _Col:
        def count(self):
            return len(MEMS)
        def get(self, include=None, **kw):
            return {"ids": [m[0] for m in MEMS], "documents": [m[3] for m in MEMS],
                    "metadatas": [dict({"type": m[1]}, **({"project": m[2]} if m[2] else {})) for m in MEMS]}
        def query(self, **kw):
            if os.environ.get("STANDIN_QUERY_FAILS"):
                raise RuntimeError("a stand-in query that fails")
            where = kw.get("where")
            if where:                   # the rule-only query: it honours the type filter and n_results, as chromadb does
                if os.environ.get("STANDIN_RULE_QUERY_FAILS"):
                    raise RuntimeError("a stand-in rule-only query that fails")
                types = set(where["type"]["$in"])
                hits = sorted((DIST[m[0]], m[0]) for m in MEMS if m[1] in types and m[0] in DIST)[:kw["n_results"]]
                return {"ids": [[i for _, i in hits]], "distances": [[d for d, _ in hits]]}
            # the query over every memory: its top hits are other kinds of memory, plus any rules in GENERAL
            n = kw.get("n_results", 20)
            ids = (sorted(GENERAL, key=GENERAL.get) + ["filler_%d" % i for i in range(n)])[:n]
            return {"ids": [ids], "distances": [[GENERAL.get(i, 0.1) for i in ids]]}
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

NAMES = ("m_profile", "m_untagged", "m_global", "m_here", "m_far", "m_close", "m_userfar", "m_ref_other")


class RuleMemoriesOnTheFirstPrompt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="recall-scope-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".claude", "skills"))
        os.symlink(ROOT, os.path.join(self.home, ".claude", "skills", "cortex"))   # recall.sh finds lib/ there
        pkg = os.path.join(self.tmp, "standin", "chromadb")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "__init__.py"), "w") as fh:
            fh.write(STANDIN)
        self.cwd = os.path.join(self.tmp, "work", "proj-here")          # the current project is proj-here
        os.makedirs(self.cwd)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def context(self, prompt, dist=None, **extra_env):
        env = dict(os.environ, HOME=self.home, PYTHONPATH=os.path.join(self.tmp, "standin"),
                   CORTEX_COLLECTION="claude_memories",              # the legacy name keeps the embedding service out
                   CORTEX_CONFIG=os.path.join(self.tmp, "no-config.json"),
                   STANDIN_DIST=json.dumps(dist) if dist else "",        # empty: the stand-in's default distances
                   STANDIN_QUERY_FAILS="", STANDIN_RULE_QUERY_FAILS="", STANDIN_GENERAL_DIST="", STANDIN_BULK="", STANDIN_NO_OTHER="", STANDIN_PROJ_MEMS="", STANDIN_PROJ_REFS="", STANDIN_FILL="",
                   CORTEX_RECALL_RULE_SHARE="",
                   CORTEX_RECALL_SCOPE_RULES="")
        env.update(extra_env)
        p = subprocess.run(["bash", os.path.join(ROOT, "recall.sh")],
                           input=json.dumps({"prompt": prompt, "transcript_path": "", "cwd": self.cwd}),
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertTrue(p.stdout.strip(), "the hook printed nothing: " + p.stderr[-400:])
        return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]

    def included(self, ctx):
        # an entry reads "[rule] <id>: ..." or, for a project or reference memory, "[ref] <id> [<project>]: ..."
        return {n for n in NAMES if re.search(r"\] %s(?: \[[^\]]*\])?:" % re.escape(n), ctx)}

    def test_untagged_global_and_current_project_rules_are_always_included(self):
        ctx = self.context("please fix the plotting script")
        self.assertTrue({"m_untagged", "m_global", "m_here"} <= self.included(ctx), ctx)

    def test_another_projects_rule_is_included_only_on_a_close_match(self):
        ctx = self.context("please fix the plotting script")
        got = self.included(ctx)
        self.assertIn("m_close", got, ctx)    # 0.2, found by the rule-only query although no rule is a top hit overall
        self.assertNotIn("m_far", got, ctx)             # distance 0.9: not close
        self.assertNotIn("m_userfar", got, ctx)         # not among the rule-only query's hits at all
        self.assertIn("2 rule memories tagged for other projects were held back", ctx)

    def test_a_remember_prompt_allows_a_looser_match_for_another_project(self):
        dist = {"m_close": 0.45, "m_far": 0.9}           # 0.45: over the 0.40 gate, under the 0.48 one
        self.assertNotIn("m_close", self.included(self.context("please fix the plotting script", dist)))
        self.assertIn("m_close", self.included(self.context("do you remember the plotting fix", dist)))

    def test_only_rule_memories_are_gated(self):
        self.assertIn("m_ref_other", self.included(self.context("please fix the plotting script")))

    def test_a_failed_query_leaves_another_projects_rules_out_and_keeps_the_rest(self):
        got = self.included(self.context("please fix the plotting script", STANDIN_QUERY_FAILS="1"))
        self.assertTrue({"m_untagged", "m_global", "m_here"} <= got, got)
        self.assertFalse({"m_close", "m_far", "m_userfar"} & got, got)

    def test_an_admitted_rule_is_ranked_by_its_own_distance_so_a_full_budget_keeps_it(self):
        # 30 long untagged rules (about 620 characters each) are more than the first prompt's budget, and come first in
        # the store's order: an admitted rule ranked at the default distance would be cut
        ctx = self.context("please fix the plotting script", STANDIN_BULK="30")
        self.assertRegex(ctx, r"Showing \d+/\d+ memories")            # the budget really overflowed
        self.assertNotIn("] m_bulk_29:", ctx)
        self.assertTrue({"m_close", "m_untagged", "m_global", "m_here"} <= self.included(ctx), ctx)
        self.assertLess(ctx.index("] m_close:"), ctx.index("] m_bulk_0:"))   # ranked ahead of the unranked rules

    def test_in_scope_rules_are_ranked_by_distance_when_no_other_projects_rule_exists(self):
        ctx = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_NO_OTHER="1")
        self.assertRegex(ctx, r"Showing \d+/\d+ memories")
        self.assertTrue({"m_untagged", "m_global", "m_here"} <= self.included(ctx), ctx)

    def test_profile_memories_lead_so_a_full_budget_keeps_them(self):
        # the README's promise: the user profile loads on every first prompt, whatever the prompt is about
        ctx = self.context("please fix the plotting script", STANDIN_BULK="30")
        self.assertRegex(ctx, r"Showing \d+/\d+ memories")            # the budget really overflowed
        self.assertRegex(ctx, r"== Profile & Rules ==\n  \[user\] m_profile:")   # it opens the rules, not fills a gap

    def test_rules_leave_room_for_the_current_projects_context(self):
        # owner decision 2026-11-30: rules take at most about 60% of the first prompt's budget while other memories
        # wait, so the current project's context loads too
        ctx = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_MEMS="5")
        self.assertIn("== Project Context ==", ctx)
        for i in range(5):                          # five need less than the 40% kept for them: all of them load
            self.assertRegex(ctx, r"\] m_proj_%d \[proj-here\]:" % i)
        self.assertIn("m_profile", self.included(ctx))                  # the profile still leads

    def test_rules_take_at_most_their_share_while_project_memories_wait(self):
        # ten project memories need more than 40% of the 13,300-character budget: the rules stop at 60% (7,980
        # characters, their header included) and fill it to within one bulk entry (about 625 characters)
        ctx = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_MEMS="10")
        rules = ctx.split("== Profile & Rules ==\n", 1)[1].split("\n\n== ", 1)[0]
        self.assertLessEqual(len(rules), 7980)
        self.assertGreater(len(rules), 7980 - 650)
        self.assertGreaterEqual(len(re.findall(r"\] m_proj_\d+ \[proj-here\]:", ctx)), 7)

    def test_what_project_memories_need_includes_their_section_header(self):
        # one project memory, and rules that pack their share to within a few characters: the project's section
        # header must come out of the room kept for it, or the only project memory is cut
        for fill in ("540", "550", "560"):
            with self.subTest(fill=fill):
                ctx = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_MEMS="1",
                                   STANDIN_NO_OTHER="1", STANDIN_FILL=fill)
                self.assertIn("== Project Context ==", ctx)
                self.assertRegex(ctx, r"\] m_proj_0 \[proj-here\]:")

    def test_room_is_kept_for_the_current_projects_references(self):
        # no project context, two references: the room kept covers tier 2 alone, with no empty tier-1 header
        ctx = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_REFS="2")
        self.assertNotIn("== Project Context ==", ctx)
        for i in range(2):
            self.assertRegex(ctx, r"\] m_pref_%d \[proj-here\]:" % i)

    def test_room_kept_for_both_project_tiers_holds_both_headers(self):
        for fill in ("500", "510", "520"):
            with self.subTest(fill=fill):
                ctx = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_MEMS="1",
                                   STANDIN_PROJ_REFS="1", STANDIN_NO_OTHER="1", STANDIN_FILL=fill)
                self.assertRegex(ctx, r"\] m_proj_0 \[proj-here\]:")
                self.assertIn("== Project References ==", ctx)
                self.assertRegex(ctx, r"\] m_pref_0 \[proj-here\]:")

    def test_the_rule_share_setting(self):
        full = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_MEMS="5",
                            CORTEX_RECALL_RULE_SHARE="1")
        self.assertNotIn("== Project Context ==", full)              # 1: no limit, the rules may take it all
        bad = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_MEMS="5",
                           CORTEX_RECALL_RULE_SHARE="banana")
        self.assertIn("== Project Context ==", bad)                   # not a number: the default share
        for value in ("0", "nan", "0.05"):           # no share, or one too small for the profile (under 0.2)
            with self.subTest(value=value):
                # thirty project memories need more than the room kept, so the share decides the rules' size
                ctx = self.context("please fix the plotting script", STANDIN_BULK="30", STANDIN_PROJ_MEMS="30",
                                   CORTEX_RECALL_RULE_SHARE=value)
                rules = ctx.split("== Profile & Rules ==\n", 1)[1].split("\n\n== ", 1)[0]
                self.assertGreater(len(rules), 7980 - 650)             # the default 60%, not the value given

    def test_rules_get_back_what_other_memories_do_not_need(self):
        # no project context to make room for: the rules may use the rest of the budget. Each bulk entry is about 625
        # characters; a strict 60% of the 13,300-character budget would hold about 12 of them
        ctx = self.context("please fix the plotting script", STANDIN_BULK="30")
        self.assertGreaterEqual(len(re.findall(r"\] m_bulk_\d+:", ctx)), 16, ctx[-300:])

    def test_without_its_own_query_a_rule_falls_back_to_the_general_querys_distance(self):
        got = self.included(self.context("please fix the plotting script", STANDIN_RULE_QUERY_FAILS="1",
                                         STANDIN_GENERAL_DIST=json.dumps({"m_close": 0.2})))
        self.assertIn("m_close", got)
        self.assertNotIn("m_far", got)

    def test_the_switch_turns_the_gate_off(self):
        got = self.included(self.context("please fix the plotting script", CORTEX_RECALL_SCOPE_RULES="0"))
        self.assertTrue({"m_far", "m_userfar", "m_close"} <= got, got)


if __name__ == "__main__":
    unittest.main()
