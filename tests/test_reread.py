"""Offline tests for hooks/essence-reread.py, its installer option and its docs. Synthetic transcripts and temporary
folders only. Run from the repository root:  python3 -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "hooks", "essence-reread.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

RULES = "# Working with Alex\nRule one: do it right.\n"
MARKER = "Rule one: do it right."
NOTE = "This note is from a hook, not from the user."
START = ("[Landscape re-read] Session start: read the person's action rules below before you reply, "
         "and act by them. " + NOTE)


def asst(n, model="claude-test-model", side=False):
    return {"type": "assistant", "isSidechain": side,
            "message": {"model": model, "role": "assistant", "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": 1, "cache_read_input_tokens": n - 1,
                                  "cache_creation_input_tokens": 0, "output_tokens": 5}}}


def user(text="hi"):
    return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": text}}


def compact():
    return {"type": "user", "isCompactSummary": True, "isSidechain": False,
            "message": {"role": "user", "content": "This session is being continued from a previous conversation..."}}


def header(pct, win, mark, also=""):
    return (f"[Landscape re-read] Context is at {pct}% of the {win}k window, past the {mark}% mark{also}. "
            f"Re-read the person's action rules below and keep acting by them. " + NOTE)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.essence = os.path.join(self.d, "essence")
        os.makedirs(os.path.join(self.essence, "landscapes"))
        self.rules = os.path.join(self.essence, "landscapes", "action-rules.md")
        with open(self.rules, "w") as f:
            f.write(RULES)
        self.state = os.path.join(self.essence, "reread-state.json")
        self.tx = os.path.join(self.d, "tx.jsonl")
        open(self.tx, "w").close()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("ESSENCE_")}
        self.env.update({"ESSENCE_DIR": self.essence, "HOME": self.d})

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, *entries):
        with open(self.tx, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def run_hook(self, mode="prompt", stdin=None, **extra):
        if stdin is None:
            stdin = json.dumps({"transcript_path": self.tx, "hook_event_name": "UserPromptSubmit"})
        env = dict(self.env, **extra)
        p = subprocess.run([sys.executable, SCRIPT, mode], input=stdin, capture_output=True, text=True,
                           env=env, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        return p.stdout

    def framed(self, head):
        return f"{head}\n\n----- ~/essence/landscapes/action-rules.md -----\n{RULES.rstrip()}\n----- end of landscape -----\n"


class StartMode(Base):
    def test_session_start_prints_header_and_file(self):
        self.assertEqual(self.run_hook("start", stdin=""), self.framed(START))

    def test_after_compaction_is_the_same_start_mode(self):
        # SessionStart with source "compact" runs the same command; the output does not depend on stdin.
        out = self.run_hook("start", stdin=json.dumps({"source": "compact"}))
        self.assertEqual(out, self.framed(START))

    def test_missing_file_is_silent(self):
        os.unlink(self.rules)
        self.assertEqual(self.run_hook("start", stdin=""), "")

    def test_empty_file_is_silent(self):
        with open(self.rules, "w") as f:
            f.write("  \n\n")
        self.assertEqual(self.run_hook("start", stdin=""), "")

    def test_a_folder_in_place_of_the_file_is_silent(self):
        os.unlink(self.rules)
        os.mkdir(self.rules)
        self.assertEqual(self.run_hook("start", stdin=""), "")

    def test_binary_file_is_silent(self):
        with open(self.rules, "wb") as f:
            f.write(b"\x00\x01\x02\xff\xfe" * 100)
        self.assertEqual(self.run_hook("start", stdin=""), "")

    def test_invalid_utf8_is_printed_with_replacement(self):
        with open(self.rules, "wb") as f:
            f.write(b"Rule two: \xff\xfe stay calm.\n")
        out = self.run_hook("start", stdin="")
        self.assertIn("Rule two: �� stay calm.", out)

    def test_huge_file_prints_a_read_instruction_not_the_text(self):
        with open(self.rules, "w") as f:
            f.write("x" * 5_000_000)
        out = self.run_hook("start", stdin="")
        self.assertEqual(out, START + "\n\nThe landscape is too long to print here (hook output is capped). "
                         "Read the whole file now with the Read tool: ~/essence/landscapes/action-rules.md\n")

    def test_output_stays_under_the_cap_near_the_limit(self):
        # A 9,815 character file plus the header passes 10,000 characters; the hook must not print it inline.
        with open(self.rules, "w") as f:
            f.write("y" * 9815)
        out = self.run_hook("start", stdin="")
        self.assertLess(len(out), 10_000)
        self.assertNotIn("yyyy", out)
        self.assertIn("Read the whole file now", out)

    def test_file_and_person_settings(self):
        other = os.path.join(self.d, "elsewhere.md")
        with open(other, "w") as f:
            f.write("Rule three: ask first.\n")
        out = self.run_hook("start", stdin="", ESSENCE_REREAD_FILE=other, ESSENCE_PERSON="Alex")
        self.assertEqual(out, "[Landscape re-read] Session start: read Alex's action rules below before you reply, "
                         "and act by them. " + NOTE + "\n\n----- ~/elsewhere.md -----\nRule three: ask first.\n"
                         "----- end of landscape -----\n")

    def test_max_chars_setting(self):
        out = self.run_hook("start", stdin="", ESSENCE_REREAD_MAX_CHARS="100")
        self.assertIn("Read the whole file now", out)
        self.assertNotIn(MARKER, out)


class PromptMode(Base):
    def test_below_33_silent(self):
        self.add(user(), asst(50_000))
        self.assertEqual(self.run_hook(), "")

    def test_crossing_33_fires_once(self):
        self.add(user(), asst(50_000))
        self.assertEqual(self.run_hook(), "")
        self.add(user(), asst(70_000))
        self.assertEqual(self.run_hook(), self.framed(header(35, 200, 33)))
        self.add(user(), asst(80_000))
        self.assertEqual(self.run_hook(), "")

    def test_crossing_66_once_after_33(self):
        self.add(user(), asst(70_000))
        self.assertEqual(self.run_hook(), self.framed(header(35, 200, 33)))
        self.add(user(), asst(140_000))
        self.assertEqual(self.run_hook(), self.framed(header(70, 200, 66)))
        self.add(user(), asst(150_000))
        self.assertEqual(self.run_hook(), "")
        self.add(user(), asst(190_000))
        self.assertEqual(self.run_hook(), "")

    def test_jump_past_66_fires_one_print_for_both(self):
        self.add(user(), asst(150_000))
        out = self.run_hook()
        self.assertEqual(out, self.framed(header(75, 200, 66, " (this also covers the 33% mark)")))
        self.assertEqual(out.count("[Landscape re-read]"), 1)
        self.add(user(), asst(160_000))
        self.assertEqual(self.run_hook(), "")

    def test_compaction_resets_marks(self):
        self.add(user(), asst(150_000))
        self.assertIn("66% mark", self.run_hook())
        self.add(compact())
        self.assertEqual(self.run_hook(), "")          # after a compaction the usage is unknown: 0, no re-fire
        self.add(user(), asst(30_000))
        self.assertEqual(self.run_hook(), "")
        self.add(user(), asst(70_000))
        self.assertEqual(self.run_hook(), self.framed(header(35, 200, 33)))
        self.add(user(), asst(140_000))
        self.assertEqual(self.run_hook(), self.framed(header(70, 200, 66)))

    def test_summary_text_counts_as_compaction(self):
        self.add(user(), asst(150_000))
        self.run_hook()
        self.add(user("This session is being continued from a previous conversation. Summary..."))
        self.add(user(), asst(70_000))
        self.assertEqual(self.run_hook(), self.framed(header(35, 200, 33)))

    def test_sidechain_and_agent_entries_ignored(self):
        agent = asst(190_000)
        agent["agentId"] = "a1"
        self.add(user(), asst(30_000), asst(190_000, side=True), agent)
        self.assertEqual(self.run_hook(), "")

    def test_large_usage_switches_to_1m_window(self):
        self.add(user(), asst(250_000))                 # past 200k: a 1M window, 25%
        self.assertEqual(self.run_hook(), "")
        self.add(user(), asst(340_000))
        self.assertEqual(self.run_hook(), self.framed(header(34, 1000, 33)))

    def test_window_upgrade_clears_marks_not_reached(self):
        self.add(user(), asst(150_000))                 # 75% of the 200k guess
        self.assertIn("66% mark", self.run_hook())
        self.add(user(), asst(210_000))                 # now known 1M: 21%, both marks cleared
        self.assertEqual(self.run_hook(), "")
        self.add(user(), asst(400_000))
        self.assertEqual(self.run_hook(), self.framed(header(40, 1000, 33)))

    def test_1m_model_id(self):
        self.add(user(), asst(150_000, model="claude-test-model[1m]"))
        self.assertEqual(self.run_hook(), "")

    def test_window_setting(self):
        self.add(user(), asst(150_000))
        self.assertEqual(self.run_hook(ESSENCE_REREAD_WINDOW="1000000"), "")
        self.add(user(), asst(400_000))
        self.assertEqual(self.run_hook(ESSENCE_REREAD_WINDOW="1000000"), self.framed(header(40, 1000, 33)))

    def test_marks_setting(self):
        env = {"ESSENCE_REREAD_MARKS": "50, 90"}
        self.add(user(), asst(70_000))                  # 35%: under the first custom mark
        self.assertEqual(self.run_hook(**env), "")
        self.add(user(), asst(110_000))                 # 55%
        self.assertEqual(self.run_hook(**env), self.framed(header(55, 200, 50)))
        self.add(user(), asst(150_000))                 # 75%: not a mark any more
        self.assertEqual(self.run_hook(**env), "")
        self.add(user(), asst(185_000))                 # 92%
        self.assertEqual(self.run_hook(**env), self.framed(header(92, 200, 90)))

    def test_three_marks_crossed_at_once(self):
        self.add(user(), asst(190_000))                 # 95%
        out = self.run_hook(ESSENCE_REREAD_MARKS="25,50,75")
        self.assertEqual(out, self.framed(header(95, 200, 75, " (this also covers the 25% and 50% marks)")))

    def test_model_remembered_from_other_transcript(self):
        other = os.path.join(self.d, "other.jsonl")
        with open(other, "w") as f:
            f.write(json.dumps(asst(500_000)) + "\n")
        self.run_hook(stdin=json.dumps({"transcript_path": other}))
        self.add(user(), asst(150_000))                 # the same model is known as 1M: 15%
        self.assertEqual(self.run_hook(), "")

    def test_learn_mode_seeds_big_models(self):
        proj = os.path.join(self.d, ".claude", "projects", "p")
        os.makedirs(proj)
        with open(os.path.join(proj, "s.jsonl"), "w") as f:
            f.write(json.dumps(asst(500_000, model="claude-big")) + "\n")
        self.assertEqual(self.run_hook("learn", stdin=""), "models seen past 200k context: claude-big\n")
        self.add(user(), asst(150_000, model="claude-big"))
        self.assertEqual(self.run_hook(), "")

    def test_partial_last_line_waits(self):
        with open(self.tx, "a") as f:
            f.write(json.dumps(asst(150_000))[:40])
        self.assertEqual(self.run_hook(), "")

    def test_state_has_no_conversation_text_and_caps(self):
        self.add(user("PRIVATE-WORDS"), asst(150_000))
        self.run_hook()
        for i in range(105):
            p = os.path.join(self.d, f"t{i}.jsonl")
            open(p, "w").close()
            self.run_hook(stdin=json.dumps({"transcript_path": p}))
        with open(self.state) as f:
            st = f.read()
        self.assertNotIn("PRIVATE-WORDS", st)
        self.assertEqual(len(json.loads(st)["t"]), 100)

    def test_missing_transcript_silent(self):
        self.assertEqual(self.run_hook(stdin=json.dumps({"transcript_path": os.path.join(self.d, "no.jsonl")})), "")

    def test_missing_landscape_silent_but_no_crash(self):
        os.unlink(self.rules)
        self.add(user(), asst(150_000))
        self.assertEqual(self.run_hook(), "")

    def test_huge_landscape_at_a_mark_prints_the_read_instruction(self):
        with open(self.rules, "w") as f:
            f.write("z" * 2_000_000)
        self.add(user(), asst(70_000))
        self.assertEqual(self.run_hook(), header(35, 200, 33) + "\n\nThe landscape is too long to print here "
                         "(hook output is capped). Read the whole file now with the Read tool: "
                         "~/essence/landscapes/action-rules.md\n")

    def test_garbage_input(self):
        for junk in ["", "not json", "[1,2]", "null", '{"transcript_path": 5}', "\x00\xff"]:
            self.assertEqual(self.run_hook(stdin=junk), "")

    def test_garbage_transcript_and_state(self):
        with open(self.tx, "w") as f:
            f.write('garbage\n{"type":"assistant","usage":\n\x01\n[1, "assistant", "usage"]\n'
                    '{"type":"assistant","message":"usage"}\n')
        with open(self.state, "w") as f:
            f.write("{broken")
        self.assertEqual(self.run_hook(), "")

    def test_bad_settings_fall_back_to_defaults(self):
        self.add(user(), asst(70_000))
        out = self.run_hook(ESSENCE_REREAD_MARKS="abc,500", ESSENCE_REREAD_WINDOW="lots",
                            ESSENCE_REREAD_MAX_CHARS="-4")
        self.assertEqual(out, self.framed(header(35, 200, 33)))

    def test_unwritable_state_folder_fails_open(self):
        blocker = os.path.join(self.d, "file-not-folder")
        open(blocker, "w").close()
        self.add(user(), asst(70_000))
        self.assertEqual(self.run_hook(ESSENCE_DIR=blocker, ESSENCE_REREAD_FILE=self.rules), "")

    def test_unknown_mode(self):
        self.assertEqual(self.run_hook("bogus", stdin="x"), "")
        self.assertEqual(self.run_hook("", stdin="x"), "")


class ParseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("essence_reread", SCRIPT)
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)

    def test_parse_marks(self):
        p = self.m.parse_marks
        self.assertEqual(p(""), (33, 66))
        self.assertEqual(p("33,66"), (33, 66))
        self.assertEqual(p("90 10,50 50"), (10, 50, 90))
        self.assertEqual(p("0,50"), (33, 66))
        self.assertEqual(p("101"), (33, 66))
        self.assertEqual(p("5.5"), (33, 66))
        self.assertEqual(p(" , "), (33, 66))

    def test_decide(self):
        d = self.m.decide
        self.assertEqual(d([], 10.0, (33, 66)), ([], []))
        self.assertEqual(d([], 33.0, (33, 66)), ([33], [33]))
        self.assertEqual(d([33], 40.0, (33, 66)), ([33], []))
        self.assertEqual(d([33], 70.0, (33, 66)), ([33, 66], [66]))
        self.assertEqual(d([], 99.0, (33, 66)), ([33, 66], [33, 66]))


class InstallTest(unittest.TestCase):
    def reread_commands(self, home):
        with open(os.path.join(home, ".claude", "settings.json")) as f:
            hooks = json.load(f).get("hooks", {})
        return sorted(h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]
                      if "essence-reread" in h["command"])

    def test_off_by_default_on_kept_off_and_uninstall(self):
        both = ["python3 ~/.claude/scripts/essence-reread.py prompt",
                "python3 ~/.claude/scripts/essence-reread.py start"]
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if not k.startswith("ESSENCE_")}
            env["HOME"] = home
            env.pop("CLAUDE_CONFIG_DIR", None)

            def install(*args):
                r = subprocess.run(["bash", os.path.join(ROOT, "install.sh"), *args], env=env,
                                   capture_output=True, text=True)
                return r

            r = install()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.reread_commands(home), [])
            self.assertTrue(os.access(os.path.join(home, ".claude", "scripts", "essence-reread.py"), os.X_OK))
            r = install("--landscape-reread", "on")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.reread_commands(home), both)
            self.assertIn("models seen past 200k context: none", r.stdout)
            r = install()                                         # a second run keeps it on, without copies
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.reread_commands(home), both)
            self.assertIn("already has these entries; not changed", r.stdout)
            r = install("--landscape-reread", "off", "--dry-run")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.reread_commands(home), both)
            r = install("--landscape-reread", "off")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.reread_commands(home), [])
            self.assertEqual(install("--landscape-reread", "maybe").returncode, 2)
            install("--landscape-reread", "on")
            r = install("--uninstall")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(os.path.join(home, ".claude", "scripts", "essence-reread.py")))
            with open(os.path.join(home, ".claude", "settings.json")) as f:
                self.assertEqual(json.load(f), {})


class DocsTest(unittest.TestCase):
    def test_docs_name_every_setting(self):
        names = ["ESSENCE_REREAD_FILE", "ESSENCE_REREAD_MARKS", "ESSENCE_REREAD_WINDOW", "ESSENCE_REREAD_MAX_CHARS"]
        for parts in (("README.md",), ("docs", "reread.md")):
            with open(os.path.join(ROOT, *parts)) as f:
                text = f.read()
            for n in names:
                self.assertIn(f"`{n}`", text, "/".join(parts))

    def test_example_block_matches_the_docs(self):
        with open(os.path.join(ROOT, "examples", "settings-hooks-reread.json")) as f:
            block = json.load(f)
        self.assertEqual(sorted(block["hooks"]), ["SessionStart", "UserPromptSubmit"])
        self.assertEqual(block["hooks"]["SessionStart"][0]["matcher"], "startup|compact")
        with open(os.path.join(ROOT, "docs", "reread.md")) as f:
            doc = f.read()
        self.assertIn("python3 ~/.claude/scripts/essence-reread.py start", doc)
        self.assertIn("python3 ~/.claude/scripts/essence-reread.py prompt", doc)

    def test_reread_files_hold_nothing_personal(self):
        from test_studio_public import PATTERN
        files = [os.path.join(ROOT, *p) for p in (
            ("hooks", "essence-reread.py"), ("tests", "test_reread.py"), ("docs", "reread.md"),
            ("examples", "settings-hooks-reread.json"))]
        hits = []
        for path in files:
            with open(path) as f:
                for n, line in enumerate(f.read().splitlines(), 1):
                    if PATTERN.search(line) or chr(0x2014) in line:
                        hits.append("%s:%d" % (os.path.relpath(path, ROOT), n))
        self.assertEqual(hits, [], "personal words or em dashes (file:line only)")


if __name__ == "__main__":
    unittest.main()
