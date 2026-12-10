"""Routing, --target and environment helpers. Run: python -m unittest discover -s plugins/model-router/tests"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pipeline  # noqa: E402
import route  # noqa: E402

CFG = {
    "sizes": ["S", "M", "L", "XL"],
    "headless": {"agy": ["agy"], "claude": ["claude"]},
    "clis": {"agy": "agy", "claude": "claude"},
    "quota": {"minRemainingPct": 25},
    "scoring": {"minSamples": 3, "escalateBelow": 0.6, "halfLifeDays": 60, "exploreEvery": 5},
    "routes": {size: [{"cli": "agy", "model": "gemini", "pool": "Gemini"}, {"cli": "claude", "model": "sonnet"}]
               for size in ["S", "M", "L", "XL"]},
    "candidates": {"S": [], "M": [{"cli": "agy", "model": "neon", "pool": "Gemini"}], "L": [], "XL": []},
}
INFO = {"work": "feature", "tags": ["dotnet"]}
TODAY = "2026-12-10"


class FixedDate(route.date):
    @classmethod
    def today(cls):
        return cls.fromisoformat(TODAY)


def score(model, value, size="M", kind="primary"):
    return {"size": size, "model": model, "score": value, "date": TODAY, "work": "feature", "tags": ["dotnet"],
            "route_kind": kind}


class RoutingRecordsTests(unittest.TestCase):
    def test_forced_runs_are_left_out(self):
        records = [score("a", 1, kind="forced"), score("b", 1), score("c", 1, kind="exploring+forced"),
                   score("d", 1, kind=None)]
        self.assertEqual(["b", "d"], [r["model"] for r in route.routing_records(records)])


class TargetSelectionTests(unittest.TestCase):
    def test_low_quota_leaves_only_pool_free_targets(self):
        targets = route.available_targets(CFG, "M", {"Gemini": 10})
        self.assertEqual(["sonnet"], [t["model"] for t in targets])

    def test_candidates_join_routes_without_duplicates(self):
        targets = route.available_targets(CFG, "M", {"Gemini": 80})
        self.assertEqual(["gemini", "sonnet", "neon"], [t["model"] for t in targets])

    def test_best_score_wins(self):
        targets = route.available_targets(CFG, "M", {"Gemini": 80})
        records = [score("gemini", 0.7)] * 3 + [score("sonnet", 0.9)] * 3
        with mock.patch.object(route, "date", FixedDate):
            target, avg, n, _ = route.pick_best(targets, records, "M", INFO, CFG)
        self.assertEqual(("sonnet", 3), (target["model"], n))
        self.assertAlmostEqual(0.9, avg)

    def test_every_fifth_task_explores_an_unscored_model(self):
        targets = route.available_targets(CFG, "M", {"Gemini": 80})
        records = [score("gemini", 0.9)] * 3 + [score("sonnet", 0.9)]
        self.assertEqual("sonnet", route.pick_unscored(CFG, "M", targets, records)["model"])
        self.assertIsNone(route.pick_unscored(CFG, "M", targets, records[:3]))

    def test_weak_best_score_tries_an_unscored_model_before_escalating(self):
        records = [score("gemini", 0.3)] * 3
        reasons, kinds = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=records), \
                mock.patch.object(route, "date", FixedDate):
            size, target = route.select_target(CFG, INFO, 1, reasons, kinds)
        self.assertEqual(("M", "sonnet"), (size, target["model"]))
        self.assertIn("exploring", kinds)


class ParseTargetTests(unittest.TestCase):
    def test_valid_target(self):
        self.assertEqual({"cli": "claude", "model": "opus"}, route.parse_target("claude:opus", CFG))

    def test_cli_missing_from_clis_is_rejected(self):
        cfg = dict(CFG, headless={**CFG["headless"], "codex": ["codex"]})
        with self.assertRaises(SystemExit):
            route.parse_target("codex:x", cfg)

    def test_missing_model_is_rejected(self):
        with self.assertRaises(SystemExit):
            route.parse_target("claude", CFG)


class ClaudeEnvTests(unittest.TestCase):
    def test_desktop_app_override_is_dropped(self):
        env = {"CLAUDE_CODE_DESKTOP_APP_VERSION": "1", "ANTHROPIC_BASE_URL": "http://app", "CLAUDE_CODE_OAUTH_TOKEN": "t"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertNotIn("ANTHROPIC_BASE_URL", route.claude_env())

    def test_own_terminal_keeps_base_url(self):
        env = {"ANTHROPIC_BASE_URL": "http://proxy", "CLAUDE_CODE_OAUTH_TOKEN": "t"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual("http://proxy", route.claude_env()["ANTHROPIC_BASE_URL"])

    def test_saved_token_is_added_when_not_inherited(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(route, "user_env_var", return_value="saved"):
            self.assertEqual("saved", route.claude_env()["CLAUDE_CODE_OAUTH_TOKEN"])


class KillTreeTests(unittest.TestCase):
    def test_child_and_grandchild_are_stopped(self):
        grandchild = "import time; time.sleep(60)"
        child = ("import subprocess, sys, time; "
                 f"p = subprocess.Popen([sys.executable, '-c', {grandchild!r}]); print(p.pid, flush=True); time.sleep(60)")
        process = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE, text=True,
                                   start_new_session=True)
        grandchild_pid = int(process.stdout.readline())
        pipeline.kill_tree(process)
        self.assertIsNotNone(process.poll())
        time.sleep(1)
        self.assertFalse(pid_alive(grandchild_pid))

    def test_finished_process_keeps_its_exit_code(self):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        pipeline.kill_tree(process)
        self.assertEqual(0, process.returncode)


class MemoryDecisionTests(unittest.TestCase):
    def write(self, folder, name, kind, description):
        (folder / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: \"{description}\"\nmetadata:\n  type: {kind}\n---\n\nBody of {name}.\n",
            encoding="utf-8")

    def test_matches_decisions_by_tag_skips_cited_and_non_decision_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.write(folder, "couchbase-batching", "project", "Couchbase reads are batched per vehicle")
            self.write(folder, "cited-couchbase", "feedback", "Couchbase rule already in the plan")
            self.write(folder, "user-role", "user", "Couchbase expert")
            self.write(folder, "unrelated", "project", "Angular styling choice")
            found = pipeline.matching_memories([folder], pipeline.words("couchbase reports"), "uses `cited-couchbase`")
            self.assertEqual(["couchbase-batching"], [m["name"] for m in found])

    def test_appends_capped_section_to_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, plan = Path(tmp) / "memory", Path(tmp) / "plan.md"
            folder.mkdir()
            plan.write_text("# Plan\n", encoding="utf-8")
            for i in range(10):
                self.write(folder, f"couchbase-{i}", "project", "Couchbase decision " + "x" * 200)
            with mock.patch.object(pipeline, "memory_dirs", return_value=[folder]):
                pipeline.add_memory_decisions(Path(tmp) / "repo", plan, ["couchbase"])
            text = plan.read_text(encoding="utf-8")
            self.assertIn(pipeline.MEMORY_HEADER, text)
            self.assertLessEqual(len(text.split(pipeline.MEMORY_HEADER, 1)[1]), pipeline.MEMORY_MAX_CHARS + 200)

    def test_unreadable_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "bad.md").write_bytes(b"---\nname: bad\ndescription: couchbase \xff\xfe\n---\n")
            self.write(folder, "good-couchbase", "project", "Couchbase decision")
            found = pipeline.matching_memories([folder], pipeline.words("couchbase"), "")
            self.assertEqual(["good-couchbase"], [m["name"] for m in found])

    def test_only_backticked_name_counts_as_cited(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.write(folder, "couchbase", "project", "Couchbase decision")
            found = pipeline.matching_memories([folder], pipeline.words("couchbase"), "Read couchbase docs")
            self.assertEqual(["couchbase"], [m["name"] for m in found])
            self.assertEqual([], pipeline.matching_memories([folder], pipeline.words("couchbase"), "- `couchbase`: x"))

    def test_same_name_in_two_folders_counts_once_closest_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            near, far = Path(tmp) / "near", Path(tmp) / "far"
            near.mkdir()
            far.mkdir()
            self.write(near, "couchbase-rule", "project", "Couchbase near copy")
            self.write(far, "couchbase-rule", "project", "Couchbase far copy")
            found = pipeline.matching_memories([near, far], pipeline.words("couchbase"), "")
            self.assertEqual(["Couchbase near copy"], [m["description"] for m in found])

    def test_oversized_entry_does_not_drop_smaller_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, plan = Path(tmp) / "memory", Path(tmp) / "plan.md"
            folder.mkdir()
            plan.write_text("# Plan\n", encoding="utf-8")
            for i in range(3):
                self.write(folder, f"couchbase-big-{i}", "project", "Couchbase export reports " + "x" * 300)
            self.write(folder, "couchbase-small", "project", "Couchbase")
            with mock.patch.object(pipeline, "memory_dirs", return_value=[folder]), \
                    mock.patch.object(pipeline, "MEMORY_MAX_CHARS", 900):
                pipeline.add_memory_decisions(Path(tmp) / "repo", plan, ["couchbase", "export", "reports"])
            self.assertIn("`couchbase-small`", plan.read_text(encoding="utf-8"))

    def test_frontmatter_is_anchored_to_delimiter_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            dashed, ruled = Path(tmp) / "dashed.md", Path(tmp) / "ruled.md"
            dashed.write_text("---\nname: dashed\ndescription: a --- b\nmetadata:\n  type: project\n---\nBody\n",
                              encoding="utf-8")
            ruled.write_text("Intro\n---\nname: ruled\n---\nText\n", encoding="utf-8")
            self.assertEqual("project", pipeline.read_memory(dashed)["type"])
            self.assertIsNone(pipeline.read_memory(ruled))

    def test_no_section_when_nothing_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, plan = Path(tmp) / "memory", Path(tmp) / "plan.md"
            folder.mkdir()
            plan.write_text("# Plan\n", encoding="utf-8")
            self.write(folder, "unrelated", "project", "Angular styling choice")
            with mock.patch.object(pipeline, "memory_dirs", return_value=[folder]):
                pipeline.add_memory_decisions(Path(tmp) / "repo", plan, ["couchbase"])
            self.assertEqual("# Plan\n", plan.read_text(encoding="utf-8"))


class RunImplementerTests(unittest.TestCase):
    def test_progress_error_stops_the_model_at_once(self):
        started = time.monotonic()
        with mock.patch.object(pipeline, "read_output", side_effect=UnicodeEncodeError("cp1252", "x", 0, 1, "test")):
            with self.assertRaises(UnicodeEncodeError):
                pipeline.run_implementer({"pipeline": {"timeoutSeconds": 45}},
                                         [sys.executable, "-c", "import time; time.sleep(60)"], ".")
        self.assertLess(time.monotonic() - started, 30)

    def test_leftover_process_holding_the_pipe_is_stopped_without_waiting_for_the_timeout(self):
        grandchild = "import time; time.sleep(60)"
        child = ("import subprocess, sys; "
                 f"p = subprocess.Popen([sys.executable, '-c', {grandchild!r}]); print(p.pid, flush=True)")
        started = time.monotonic()
        run = pipeline.run_implementer({"pipeline": {"timeoutSeconds": 45}}, [sys.executable, "-c", child], ".")
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(run["timeout"])
        self.assertEqual(0, run["returncode"])
        time.sleep(1)
        self.assertFalse(pid_alive(int(run["response"].split()[0])))


def pid_alive(pid):
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class PluginVersionTests(unittest.TestCase):
    def test_real_plugin_json_has_semver(self):
        self.assertRegex(route.plugin_version(), r"^\d+\.\d+\.\d+$")

    def test_missing_plugin_json_gives_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(route, "PLUGIN_JSON", Path(tmp) / "missing.json"):
                self.assertEqual(route.plugin_version(), "unknown")


if __name__ == "__main__":
    unittest.main()
