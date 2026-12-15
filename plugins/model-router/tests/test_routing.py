"""Routing, --target and environment helpers. Run: python -m unittest discover -s plugins/model-router/tests"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import json
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pipeline  # noqa: E402
import quick  # noqa: E402
import route  # noqa: E402
import review  # noqa: E402
import tips  # noqa: E402
import notify  # noqa: E402
import repo_commands  # noqa: E402
import pr  # noqa: E402
import contextlib
import inspect
import container  # noqa: E402
import land  # noqa: E402
import learner  # noqa: E402


_DATA_DIR = tempfile.TemporaryDirectory()
_DATA_PATCH = mock.patch.object(route, "DATA", Path(_DATA_DIR.name))


def setUpModule():
    # Run-status and baseline files from tests stay out of the real data folder (CONFIG and SCORES are
    # fixed at import and not redirected by this)
    _DATA_PATCH.start()


def tearDownModule():
    _DATA_PATCH.stop()
    _DATA_DIR.cleanup()


CFG = {
    "sizes": ["S", "M", "L", "XL"],
    "headless": {"agy": ["agy"], "claude": ["claude"]},
    "clis": {"agy": "agy", "claude": "claude"},
    "quota": {"minRemainingPct": 25},
    "learner": {"enabled": False},
    "sizeFileLimits": {"S": 2, "M": 5, "L": 12},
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


class SizeCheckTests(unittest.TestCase):
    def plan(self, size, listed=0, files=None, risk=None):
        paths = "".join(f"- a{i}.py\n" for i in range(listed))
        text = f"## Files\n{paths}\n## Effort\n- Size: {size}\n"
        text += f"- Risk: {risk}\n" if risk else ""
        text += f"- Files: {files}\n" if files else ""
        return text

    def level(self, size, listed=0, files=None, cfg=CFG):
        text = self.plan(size, listed, files)
        reasons = []
        return route.checked_level(cfg, route.plan_info(text), text, reasons), reasons

    def test_m_with_seven_files_routes_l(self):
        level, reasons = self.level("M", 7)
        self.assertEqual(2, level)
        self.assertIn("plan lists 7 files (> M limit 5): routed as L", reasons)

    def test_cap_and_xl(self):
        self.assertEqual(2, self.level("S", 30)[0])
        self.assertEqual(3, self.level("XL", 30)[0])

    def test_prose_code_words_and_references_are_not_counted(self):
        text = ("## Files\n- `src/a/One.cs`\n  - query with `criteria with { From = chunk.FromUtc }`, `input.From`, "
                "`ExportChunkPlanner.ToUtc`\n- `src/b/Two.cs` (same style as `OtherTests.cs`)\n\n## Effort\n- Size: S\n")
        self.assertEqual(2, route.planned_file_count(text))
        reasons = []
        self.assertEqual(0, route.checked_level(CFG, route.plan_info(text), text, reasons))
        self.assertEqual([], reasons)

    def test_scope_paths_keep_bare_names_with_any_extension(self):
        text = "## Files\n- `src/a/One.cs`\n- `MainWindow.xaml`\n- `Strings.resx`\n"
        self.assertEqual({"src/a/one.cs", "mainwindow.xaml", "strings.resx"}, route.planned_paths(text))

    def test_bare_names_count_when_no_path_has_a_folder(self):
        self.assertEqual(3, route.planned_file_count("## Files\n- README.md\n- setup.py\n- cfg.yml\n- cfg.get\n"))

    def test_no_change_without_files_or_below_limit(self):
        self.assertEqual((1, []), self.level("M", 0))
        self.assertEqual((1, []), self.level("M", 3))
        self.assertEqual((2, []), self.level("L", 3))

    def test_files_line_larger_than_listed(self):
        self.assertEqual(2, self.level("M", 3, files=9)[0])

    def test_disabled(self):
        cfg = dict(CFG, sizeCheck={"enabled": False})
        self.assertEqual((1, []), self.level("M", 7, cfg=cfg))

    def test_risk_high_adds_after_check(self):
        text = self.plan("M", 7, risk="high")
        cfg = dict(CFG, riskBump={"high": 1}, prompt="{plan}")
        with tempfile.TemporaryDirectory() as d:
            plan = Path(d) / "p.md"
            plan.write_text(text, encoding="utf-8")
            with mock.patch.object(route, "select_target", side_effect=lambda c, i, level, *a, **k: (c["sizes"][level], {"cli": "claude", "model": "m"})), \
                    mock.patch.object(route, "set_routing_fields"):
                result = route.route_plan(plan, cfg)
        self.assertEqual("XL", result["size"] if isinstance(result, dict) else result[0])


class RoutingRecordsTests(unittest.TestCase):
    def test_forced_runs_are_left_out(self):
        records = [score("a", 1, kind="forced"), score("b", 1), score("c", 1, kind="exploring+forced"),
                   score("d", 1, kind=None)]
        self.assertEqual(["b", "d"], [r["model"] for r in route.routing_records(records)])


class TargetSelectionTests(unittest.TestCase):
    def test_low_quota_leaves_only_pool_free_targets(self):
        targets = route.available_targets(CFG, "M", {"Gemini": 10})
        self.assertEqual(["sonnet"], [t["model"] for t in targets])

    def test_stand_in_from_another_pool_only_when_the_own_pool_is_low(self):
        stand_in = {"cli": "agy", "model": "agy-claude", "pool": "Claude", "standIn": True}
        cfg = {**CFG, "routes": {**CFG["routes"], "S": [CFG["routes"]["S"][0], stand_in, CFG["routes"]["S"][1]]}}
        models = lambda pools: [t["model"] for t in route.available_targets(cfg, "S", pools)]
        self.assertEqual(["gemini", "sonnet"], models({"Gemini": 80, "Claude": 80}))
        self.assertEqual(["agy-claude", "sonnet"], models({"Gemini": 10, "Claude": 80}))
        self.assertEqual(["sonnet"], models({"Gemini": 10, "Claude": 10}))
        self.assertEqual(["sonnet"], models(None))

    def test_a_candidate_in_another_pool_does_not_hide_the_stand_in(self):
        stand_in = {"cli": "agy", "model": "agy-claude", "pool": "Claude", "standIn": True}
        cfg = {**CFG, "routes": {**CFG["routes"], "M": [CFG["routes"]["M"][0], stand_in, CFG["routes"]["M"][1]]},
               "candidates": {**CFG["candidates"], "M": [{"cli": "agy", "model": "claude-candidate", "pool": "Claude"}]}}
        targets = route.available_targets(cfg, "M", {"Gemini": 10, "Claude": 80})
        self.assertEqual(["agy-claude", "sonnet", "claude-candidate"], [t["model"] for t in targets])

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

    def test_every_fifth_task_explores_the_least_tried_model(self):
        targets = route.available_targets(CFG, "M", {"Gemini": 80})
        records = [score("gemini", 0.9)] * 3 + [score("sonnet", 0.9)]
        # neon (candidate, 0 scores) before sonnet (route, 1 score)
        self.assertEqual("neon", route.pick_unscored(CFG, "M", targets, records)["model"])
        self.assertIsNone(route.pick_unscored(CFG, "M", targets, records[:3]))

    def test_least_tried_ties_keep_config_order(self):
        targets = route.available_targets(CFG, "M", {"Gemini": 80})
        self.assertEqual("gemini", route.first_unscored(CFG, "M", targets, [])["model"])
        self.assertIsNone(route.first_unscored(CFG, "M", targets, [score(m, 0.9) for m in ("gemini", "sonnet", "neon")] * 3))

    def test_low_risk_task_of_an_explore_size_always_explores(self):
        cfg = {**CFG, "scoring": {**CFG["scoring"], "exploreLowRisk": ["M"]}}
        targets = route.available_targets(cfg, "M", {"Gemini": 80})
        records = [score("gemini", 0.9)] * 3
        self.assertEqual("sonnet", route.pick_unscored(cfg, "M", targets, records, {"risk": "low"})["model"])
        self.assertIsNone(route.pick_unscored(cfg, "M", targets, records, {"risk": "medium"}))
        self.assertIsNone(route.pick_unscored(CFG, "M", targets, records, {"risk": "low"}))

    def test_weak_best_score_tries_an_unscored_model_before_escalating(self):
        records = [score("gemini", 0.3)] * 3
        reasons, kinds = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=records), \
                mock.patch.object(route, "date", FixedDate):
            size, target = route.select_target(CFG, INFO, 1, reasons, kinds)
        self.assertEqual(("M", "sonnet"), (size, target["model"]))
        self.assertIn("exploring", kinds)


LEARNER_CFG = {
    **CFG,
    "learner": {"enabled": True, "alpha": 0.35, "ridge": 1.0, "prior": 0.75, "minScores": 0},
}


class LearnerTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(learner, "date", FixedDate)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_vectors_and_missing_optional_fields(self):
        vec = learner.context_vector("M", "feature", 5, 1.0, 0.5)
        self.assertEqual(learner.DIM, len(vec))
        self.assertEqual([1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.25, 1.0, 0.5], vec)

        # Clamping files_norm to [0, 1] and handling None/empty fields cleanly
        empty_rec = {"date": TODAY, "score": 0.8}
        r_vec = learner.record_vector(empty_rec, None, [])
        self.assertEqual([1.0] + [0.0] * 11, r_vec)

        q_vec = learner.query_vector("S", {"work": "", "tags": [], "files": None}, None)
        self.assertEqual([1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], q_vec)

        big_files = learner.context_vector("XL", "bugfix", 100, 1.0, 1.0)
        self.assertEqual(1.0, big_files[9])
        neg_files = learner.context_vector("S", "boilerplate", -3, 0.0, 0.0)
        self.assertEqual(0.0, neg_files[9])

    def test_solve_linear_does_not_mutate_inputs(self):
        mat = [[4.0, 1.0], [1.0, 3.0]]
        rhs = [1.0, 2.0]
        mat_copy = [list(row) for row in mat]
        rhs_copy = list(rhs)
        sol = learner.solve_linear(mat, rhs)
        self.assertEqual(mat_copy, mat)
        self.assertEqual(rhs_copy, rhs)
        self.assertAlmostEqual(1.0 / 11.0, sol[0])
        self.assertAlmostEqual(7.0 / 11.0, sol[1])

    def test_zero_samples_returns_prior_and_adding_samples_shrinks_std(self):
        info = {"work": "feature", "tags": ["python", "routing"], "files": 5.0}
        p0 = learner.predict([], "gemini", "M", info, "my-repo", LEARNER_CFG)
        self.assertAlmostEqual(0.75, p0["mean"])
        self.assertGreater(p0["std"], 1.5)
        self.assertEqual(0, p0["n"])
        self.assertEqual(0, p0["n_size"])

        rec = {"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
               "tags": ["python", "routing"], "files_changed": 5, "repo": "my-repo", "score": 0.9}
        p1 = learner.predict([rec], "gemini", "M", info, "my-repo", LEARNER_CFG)
        p4 = learner.predict([rec] * 4, "gemini", "M", info, "my-repo", LEARNER_CFG)
        self.assertLess(p1["std"], p0["std"])
        self.assertLess(p4["std"], p1["std"])
        self.assertGreater(p4["mean"], 0.75)
        self.assertEqual(4, p4["n_size"])

    def test_zero_scores_picks_first_in_config_order_as_exploring(self):
        reasons, kinds = [], []
        info = {"work": "feature", "tags": ["dotnet"], "files": 4.0}
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=[]):
            size, target = route.select_target(LEARNER_CFG, info, 1, reasons, kinds, repo="app")
        self.assertEqual(("M", "gemini"), (size, target["model"]))
        self.assertIn("exploring", kinds)
        self.assertTrue(any("exploring gemini" in r for r in reasons))
        self.assertTrue(any("Gemini 80% left" in r for r in reasons))

    def test_time_decay_weighs_recent_records_more_than_old_ones(self):
        self.assertAlmostEqual(1.0, learner.decay_weight(TODAY, 60, today=FixedDate.today()))
        self.assertAlmostEqual(0.5, learner.decay_weight("2026-10-11", 60, today=FixedDate.today()))
        info = {"work": "feature", "tags": ["python"], "files": 3.0}
        old_bad = [{"date": "2026-04-01", "model": "gemini", "size": "M", "work": "feature",
                    "tags": ["python"], "files_changed": 3, "repo": "r", "score": 0.1}] * 3
        recent_good = [{"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
                        "tags": ["python"], "files_changed": 3, "repo": "r", "score": 1.0}] * 3
        pred = learner.predict(old_bad + recent_good, "gemini", "M", info, "r", LEARNER_CFG)
        self.assertGreater(pred["mean"], 0.85)

    def test_context_features_steer_picks_between_matching_and_mismatched_models(self):
        targets = [{"cli": "agy", "model": "gemini"}, {"cli": "claude", "model": "sonnet"}]
        records = (
            # gemini excels on (M, feature, repoA, angular) but struggles on (M, bugfix, repoB, dotnet)
            [{"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
              "tags": ["angular"], "files_changed": 4, "repo": "repoA", "score": 1.0}] * 5
            + [{"date": TODAY, "model": "gemini", "size": "M", "work": "bugfix",
                "tags": ["dotnet"], "files_changed": 4, "repo": "repoB", "score": 0.2}] * 5
            # sonnet excels on (M, bugfix, repoB, dotnet) but struggles on (M, feature, repoA, angular)
            + [{"date": TODAY, "model": "sonnet", "size": "M", "work": "bugfix",
                "tags": ["dotnet"], "files_changed": 4, "repo": "repoB", "score": 1.0}] * 5
            + [{"date": TODAY, "model": "sonnet", "size": "M", "work": "feature",
                "tags": ["angular"], "files_changed": 4, "repo": "repoA", "score": 0.2}] * 5
        )
        w_a, _, exp_a, _, _ = learner.pick_learned(
            targets, records, "M", {"work": "feature", "tags": ["angular"], "files": 4.0}, "repoA", LEARNER_CFG)
        w_b, _, exp_b, _, _ = learner.pick_learned(
            targets, records, "M", {"work": "bugfix", "tags": ["dotnet"], "files": 4.0}, "repoB", LEARNER_CFG)
        self.assertEqual("gemini", w_a["model"])
        self.assertFalse(exp_a)
        self.assertEqual("sonnet", w_b["model"])
        self.assertFalse(exp_b)

    def test_uncertainty_explores_unscored_candidate_and_stops_exploring_poor_model(self):
        info = {"work": "feature", "tags": ["dotnet"], "files": 4.0}
        # gemini & sonnet have solid known scores (~0.82), neon is brand new (0 samples -> high UCB)
        base_records = (
            [{"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
              "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.82}] * 6
            + [{"date": TODAY, "model": "sonnet", "size": "M", "work": "feature",
                "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.85}] * 6
        )
        reasons, kinds = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=base_records):
            size, target = route.select_target(LEARNER_CFG, info, 1, reasons, kinds, repo="app")
        self.assertEqual(("M", "neon"), (size, target["model"]))
        self.assertIn("exploring", kinds)

        # Once neon repeatedly scores poorly (0.2 across >= minSamples), its std shrinks and sonnet wins cleanly
        poor_neon = [{"date": TODAY, "model": "neon", "size": "M", "work": "feature",
                      "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.2}] * 4
        reasons2, kinds2 = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=base_records + poor_neon):
            size2, target2 = route.select_target(LEARNER_CFG, info, 1, reasons2, kinds2, repo="app")
        self.assertEqual(("M", "sonnet"), (size2, target2["model"]))
        self.assertNotIn("exploring", kinds2)
        self.assertTrue(any(r.startswith("learned ") for r in reasons2))

    def test_escalation_waits_for_unscored_models_then_escalates_when_all_confident_and_weak(self):
        info = {"work": "feature", "tags": ["dotnet"], "files": 4.0}
        weak_two = (
            [{"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
              "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.2}] * 4
            + [{"date": TODAY, "model": "sonnet", "size": "M", "work": "feature",
                "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.25}] * 4
        )
        # neon at M still has 0 samples -> try neon at M before escalating to L
        reasons, kinds = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=weak_two):
            size, target = route.select_target(LEARNER_CFG, info, 1, reasons, kinds, repo="app")
        self.assertEqual(("M", "neon"), (size, target["model"]))
        self.assertNotIn("escalated", kinds)
        self.assertIn("exploring", kinds)

        # All three M models have >= minSamples and low predicted mean -> escalate to L
        weak_all = weak_two + [
            {"date": TODAY, "model": "neon", "size": "M", "work": "feature",
             "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.2}
        ] * 4 + [
            {"date": TODAY, "model": "sonnet", "size": "L", "work": "feature",
             "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.9}
        ] * 4
        reasons2, kinds2 = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=weak_all):
            size2, target2 = route.select_target(LEARNER_CFG, info, 1, reasons2, kinds2, repo="app")
        self.assertEqual("L", size2)
        self.assertIn("escalated", kinds2)
        self.assertTrue(any("on M, up one size" in r and "predicted" in r for r in reasons2))

    def test_plan_info_extracts_files_and_route_plan_passes_repo(self):
        text = "## Effort\n- Size: M\n- Risk: low\n- Files: 5\n- Work: feature\n- Tags: python, routing\n"
        info = route.plan_info(text)
        self.assertEqual(5.0, info["files"])

        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "task.md"
            plan.write_text(text, encoding="utf-8")
            cfg = {**LEARNER_CFG, "riskBump": {"high": 1}, "prompt": "do {plan}",
                   "clis": {"agy": "agy {model} {prompt}", "claude": "claude {model} {prompt}"}}
            with mock.patch.object(route, "repo_name", return_value="claude-model-router") as rn, \
                    mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                    mock.patch.object(route, "load_scores", return_value=[]):
                routed = route.route_plan(plan, cfg)
            rn.assert_called_once_with(plan)
            self.assertEqual("M", routed["size"])
            self.assertIn("Route kind: exploring", plan.read_text(encoding="utf-8"))

    def test_disabling_learner_preserves_legacy_fixed_rule_routing(self):
        legacy_cfg = {**LEARNER_CFG, "learner": {"enabled": False}}
        records = [score("gemini", 0.7)] * 3 + [score("sonnet", 0.9)] * 3
        reasons, kinds = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                mock.patch.object(route, "load_scores", return_value=records), \
                mock.patch.object(route, "date", FixedDate):
            size, target = route.select_target(legacy_cfg, INFO, 1, reasons, kinds, repo="app")
        self.assertEqual(("M", "sonnet"), (size, target["model"]))
        self.assertEqual([], kinds)
        self.assertTrue(any(r.startswith("best score 0.90") for r in reasons))

    def test_forced_records_and_default_routing_json_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(route, "DATA", Path(tmp)), \
                    mock.patch.object(route, "CONFIG", Path(tmp) / "routing.json"):
                default_cfg = route.load_config()
        self.assertEqual({"enabled": True, "alpha": 0.35, "ridge": 1.0, "prior": 0.75, "minScores": 30}, default_cfg["learner"])

        forced = [score("gemini", 0.0, kind="forced"), score("gemini", 0.0, kind="exploring+forced")]
        pred = learner.predict(forced, "gemini", "M", INFO, "app", LEARNER_CFG)
        self.assertEqual(0, pred["n"])
        self.assertAlmostEqual(0.75, pred["mean"])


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


class ClaudeStreamTests(unittest.TestCase):
    def test_tool_uses_print_and_result_event_is_the_data(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init"}) + "\n",
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "looking"},
                {"type": "tool_use", "name": "Bash", "input": {"command": "git status"}},
                {"type": "tool_use", "name": "Edit", "input": {"file_path": "a.py", "old_string": "x"}}]}}) + "\n",
            json.dumps({"type": "result", "result": "done", "usage": {"output_tokens": 7}}) + "\n",
        ]
        with mock.patch("builtins.print") as printed:
            _, data = pipeline.read_output(lines)
        shown = [call.args[0] for call in printed.call_args_list]
        self.assertEqual(shown, ["  [implementer] Bash git status", "  [implementer] Edit a.py"])
        self.assertEqual(data["result"], "done")
        self.assertEqual(data["usage"]["output_tokens"], 7)

    def test_event_stream_keeps_only_a_tail(self):
        lines = [json.dumps({"type": "user", "n": i}) + "\n" for i in range(pipeline.STREAM_TAIL_LINES + 50)]
        lines.append(json.dumps({"type": "result", "result": "done"}) + "\n")
        stdout, data = pipeline.read_output(lines)
        self.assertEqual(pipeline.STREAM_TAIL_LINES, len(stdout.splitlines()))
        self.assertEqual("done", data["result"])

    def test_pretty_printed_json_object_still_parses(self):
        with mock.patch("builtins.print"):
            _, data = pipeline.read_output(['{\n', '  "result": "ok"\n', '}\n'])
        self.assertEqual("ok", data["result"])

    def test_single_json_object_still_parses(self):
        with mock.patch("builtins.print") as printed:
            _, data = pipeline.read_output([json.dumps({"result": "ok"})])
        printed.assert_not_called()
        self.assertEqual(data["result"], "ok")


class PluginVersionTests(unittest.TestCase):
    def test_real_plugin_json_has_semver(self):
        self.assertRegex(route.plugin_version(), r"^\d+\.\d+\.\d+$")

    def test_missing_plugin_json_gives_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(route, "PLUGIN_JSON", Path(tmp) / "missing.json"):
                self.assertEqual(route.plugin_version(), "unknown")


class QuickTests(unittest.TestCase):
    def test_slugify_formats_cuts_and_rejects_empty(self):
        self.assertEqual("quick-add-excel-export-to-trips-page",
                         quick.slugify("Add Excel export to Trips page!"))
        long_text = " ".join(f"feature{i}" for i in range(20))
        slug = quick.slugify(long_text)
        self.assertTrue(slug.startswith(quick.QUICK_PREFIX))
        self.assertEqual(quick.SLUG_MAX, len(slug))
        short_twenty = quick.slugify(" ".join(f"w{i}" for i in range(20)))
        self.assertEqual("quick-w0-w1-w2-w3-w4-w5", short_twenty)
        with self.assertRaises(SystemExit):
            quick.slugify("")
        with self.assertRaises(SystemExit):
            quick.slugify("!!! ???")

    def test_guess_risk_matches_whole_words(self):
        self.assertEqual("high", quick.guess_risk("fix auth token refresh"))
        self.assertEqual("low", quick.guess_risk("rename DTO field"))
        self.assertEqual("low", quick.guess_risk("author"))

    def test_guess_work_classifies_task(self):
        self.assertEqual("bugfix", quick.guess_work("fix crash in mapper"))
        self.assertEqual("refactor", quick.guess_work("rename X to Y"))
        self.assertEqual("feature", quick.guess_work("add column"))

    def test_detect_tags_and_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertEqual([], quick.detect_tags(repo))
            self.assertIsNone(repo_commands.detect(repo)["build"])
            (repo / "App.sln").write_text("", encoding="utf-8")
            (repo / "angular.json").write_text("{}", encoding="utf-8")
            self.assertEqual(["angular", "dotnet"], quick.detect_tags(repo))
            self.assertEqual("dotnet build App.sln", repo_commands.detect(repo)["build"])

    def test_plan_text_parses_via_route_plan_info(self):
        text = quick.plan_text(
            task="Add export button",
            slug="quick-add-export-button",
            base="master",
            size="S",
            risk="low",
            work="feature",
            tags=["angular", "dotnet"],
            build="dotnet build App.sln",
            done=["Export button renders"],
        )
        info = route.plan_info(text)
        self.assertEqual("S", info["planned_size"])
        self.assertEqual("low", info["risk"])
        self.assertEqual("feature", info["work"])
        self.assertEqual(["angular", "dotnet"], info["tags"])
        self.assertEqual("dotnet build App.sln", info["build"])
        self.assertIn("1. Export button renders\n2. dotnet build App.sln passes", text)

        no_build = quick.plan_text(
            task="Update README",
            slug="quick-update-readme",
            base="master",
            size="S",
            risk="low",
            work="feature",
            tags=[],
            build=None,
            done=[],
        )
        self.assertIsNone(route.plan_info(no_build)["build"])
        self.assertNotIn("- Tags:", no_build)
        self.assertEqual(route.plan_info(no_build)["tags"], [])
        self.assertIn("1. Update README\n", no_build)

    def test_unique_slug_increments_when_plan_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / ".plans").mkdir(parents=True)
            (repo / ".plans" / "quick-add-col.md").write_text("# Plan", encoding="utf-8")
            with mock.patch.object(quick, "branch_exists", return_value=False), \
                    mock.patch.object(quick, "load_config", return_value={"pipeline": {"branchPrefix": "ai/"}}):
                self.assertEqual("quick-add-col-2", quick.unique_slug(repo, "quick-add-col"))

    def test_rejects_large_sizes_without_writing_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad_size in ("L", "XL"):
                stderr = io.StringIO()
                with mock.patch.object(sys, "argv", ["quick.py", "big refactor", "--repo", tmp, "--size", bad_size]), \
                        mock.patch("sys.stderr", stderr):
                    with self.assertRaises(SystemExit) as ctx:
                        quick.main()
                self.assertNotEqual(0, ctx.exception.code)
                self.assertIn("write a handoff plan for L/XL work", stderr.getvalue())
                self.assertFalse((Path(tmp) / ".plans").exists())

    def test_main_writes_plan_and_invokes_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            calls = []

            def fake_git(args, cwd):
                if args == ["rev-parse", "--show-toplevel"]:
                    return str(repo) + "\n"
                if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                    return "main\n"
                raise SystemExit(1)

            def fake_run(cmd):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            stdout = io.StringIO()
            argv = ["quick.py", "Fix null crash", "--repo", str(repo), "--tags", "dotnet",
                    "--build", "dotnet build", "--done", "No crash on null", "--dry-run"]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(quick, "git", side_effect=fake_git), \
                    mock.patch.object(quick, "ensure_plans_excluded"), \
                    mock.patch.object(quick, "load_config", return_value={"pipeline": {"branchPrefix": "ai/"}}), \
                    mock.patch.object(quick, "repo_name", return_value=None), \
                    mock.patch.object(quick.repo_commands, "get", return_value={"build": None, "test": None}), \
                    mock.patch.object(subprocess, "run", side_effect=fake_run), \
                    mock.patch("sys.stdout", stdout):
                with self.assertRaises(SystemExit) as ctx:
                    quick.main()
            self.assertEqual(0, ctx.exception.code)
            plan = repo / ".plans" / "quick-fix-null-crash.md"
            self.assertTrue(plan.exists())
            info = route.plan_info(plan.read_text(encoding="utf-8"))
            self.assertEqual(("S", "low", "bugfix", ["dotnet"], "dotnet build"),
                             (info["planned_size"], info["risk"], info["work"], info["tags"], info["build"]))
            self.assertEqual(1, len(calls))
            self.assertIn("--dry-run", calls[0])
            self.assertIn("main", calls[0])

    def test_build_override_keeps_repo_test_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def fake_git(args, cwd):
                if args == ["rev-parse", "--show-toplevel"]:
                    return str(repo) + "\n"
                if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                    return "main\n"
                raise SystemExit(1)

            argv = ["quick.py", "Fix null crash", "--repo", str(repo), "--tags", "dotnet",
                    "--build", "dotnet build A.csproj", "--dry-run"]
            remembered = {"build": "dotnet build App.sln", "test": "dotnet test App.sln"}
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(quick, "git", side_effect=fake_git), \
                    mock.patch.object(quick, "ensure_plans_excluded"), \
                    mock.patch.object(quick, "load_config", return_value={"pipeline": {"branchPrefix": "ai/"}}), \
                    mock.patch.object(quick.repo_commands, "get", return_value=dict(remembered)), \
                    mock.patch.object(quick, "repo_name", return_value=None), \
                    mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
                    mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(SystemExit):
                    quick.main()
            info = route.plan_info((repo / ".plans" / "quick-fix-null-crash.md").read_text(encoding="utf-8"))
            self.assertEqual(("dotnet build A.csproj", "dotnet test App.sln"), (info["build"], info["test"]))


class TipsTests(unittest.TestCase):
    CFG = {"tips": {"model": "haiku", "maxPerReview": 3, "maxPerRun": 8}}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(tips, "TIPS", Path(self.tmp.name) / "data" / "tips.jsonl")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_append_to_plan_replaces_tips_of_previous_model(self):
        tips.save("repo", "m1", "t1", ["old tip"])
        tips.save("repo", "m2", "t1", ["new tip"])
        plan = Path(self.tmp.name) / "plan.md"
        plan.write_text("# Plan\n\n## Routing\n- Model: m1\n", encoding="utf-8")
        tips.append_to_plan(plan, "repo", "m1", 8)
        tips.append_to_plan(plan, "repo", "m2", 8)
        text = plan.read_text(encoding="utf-8")
        self.assertNotIn("old tip", text)
        self.assertIn("new tip", text)
        self.assertEqual(text.count(tips.TIPS_HEADER), 1)
        self.assertIn("## Routing", text)

    def test_save_write_error_warns_and_returns_zero(self):
        with mock.patch.object(Path, "open", side_effect=PermissionError("locked")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(tips.save("repo", "m1", "t1", ["tip"]), 0)
        self.assertIn("cannot write", err.getvalue())

    def test_save_load_dedup_newest_first_and_limit(self):
        tips.save("repo", "m1", "t1", ["first", "second"])
        tips.save("repo", "m1", "t2", ["SECOND", "third"])
        self.assertEqual(["third", "second", "first"], tips.load("repo", "m1", 8))
        self.assertEqual(["third", "second"], tips.load("repo", "m1", 2))

    def test_filters_by_repo_and_model(self):
        tips.save("repo", "m1", "t", ["a"])
        tips.save("other", "m1", "t", ["b"])
        tips.save("repo", "m2", "t", ["c"])
        self.assertEqual(["a"], tips.load("repo", "m1", 8))

    def test_missing_file_and_corrupt_line(self):
        self.assertEqual([], tips.load("repo", "m1", 8))
        tips.save("repo", "m1", "t", ["a"])
        with tips.TIPS.open("a", encoding="utf-8") as f:
            f.write("not json\n")
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(["a"], tips.load("repo", "m1", 8))

    def test_distill_parses_dashed_lines(self):
        with mock.patch.object(review, "run_claude", return_value=("- a\n- b\nnoise\n- " + "x" * 300, None)):
            self.assertEqual(["a", "b"], tips.distill("finding", Path("."), self.CFG))

    def test_distill_none_and_failure(self):
        with mock.patch.object(review, "run_claude", return_value=("NONE", None)):
            self.assertEqual([], tips.distill("finding", Path("."), self.CFG))
        with mock.patch.object(review, "run_claude", side_effect=SystemExit("boom")),                 mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual([], tips.distill("finding", Path("."), self.CFG))
        self.assertIn("tip distillation failed", err.getvalue())

    def test_append_to_plan_only_when_tips_exist(self):
        plan = Path(self.tmp.name) / "plan.md"
        plan.write_text("# Plan\n", encoding="utf-8")
        tips.append_to_plan(plan, "repo", "m1", 8)
        self.assertNotIn(tips.TIPS_HEADER, plan.read_text(encoding="utf-8"))
        tips.save("repo", "m1", "t", ["avoid x"])
        tips.append_to_plan(plan, "repo", "m1", 8)
        text = plan.read_text(encoding="utf-8")
        self.assertIn(tips.TIPS_HEADER, text)
        self.assertIn("- avoid x", text)


FIX_CFG = {**CFG, "tips": {"maxPerRun": 8}, "pipeline": {"branchPrefix": "ai/", "timeoutSeconds": 5, "prompt": "do {plan}",
                               "fixPrompt": "fix {plan} per {report}"}}


SONNET = {"cli": "claude", "model": "sonnet"}


OPUS = {"cli": "claude", "model": "opus"}


GEMINI = {"cli": "agy", "model": "gemini"}


def verdict(name):
    return {"verdict": name, "bugs": 0, "files": 1, "lines": 1, "reviewer": "r", "first_confirmed": None}


def run_ok():
    return {"timeout": False, "returncode": 0, "stderr": "", "response": "", "data": {}, "seconds": 1, "tokens": 1}


class FixRoundTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        (self.repo / ".plans").mkdir(parents=True)
        self.plan = self.repo / ".plans" / "task.md"
        self.plan.write_text("## Effort\n- Size: M\n- Risk: low\n- Work: feature\n- Tags: dotnet\n", encoding="utf-8")
        self.worktree_plan = Path(tmp.name) / "repo-task" / ".plans" / "task.md"

    def run_main(self, reviews, fix_commits=(1, 1), forced=None, routed_size="M", escalate_to=OPUS, dirty=False):
        """Run pipeline.main with mocks; returns (fix_round calls, run_review calls, route_plan calls)."""
        counts = iter(["1", *[str(c) for c in fix_commits]])
        review_iter = iter(reviews)
        plan_text = f"## Routing\n- Routed size: {routed_size}\n"

        def fake_git(args, cwd=None):
            if args[0] == "rev-parse" and "--show-toplevel" in args:
                return str(self.repo)
            if args[0] == "rev-parse":
                return "abc"
            if args[:2] == ["worktree", "add"]:
                Path(args[2]).mkdir(parents=True)
            if args[0] == "rev-list":
                return next(counts)
            if args[0] == "status":
                return " M a.py" if dirty else ""
            return ""

        def fake_copy(src, dst):
            Path(dst).write_text(plan_text, encoding="utf-8")

        reviews_called, fixes, routes = [], [], []

        def fake_review(plan, base, round_number):
            reviews_called.append(round_number)
            return next(review_iter)

        def fake_route(plan, cfg, escalate=False, forced=None, dial=None):
            routes.append(escalate)
            return {"size": "L", "target": escalate_to if escalate else SONNET, "reasons": []}

        def fake_run(cfg, argv, worktree, env=None):
            if argv[-1].startswith("fix"):
                fixes.append(argv[-1])
            return run_ok()

        info = {"tags": [], "model": "sonnet", "route_kind": None, "routed_size": routed_size}
        argv = ["main.py", str(self.plan), "--base", "master"] + (["--target", "claude:sonnet"] if forced else [])
        patches = [
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(pipeline, "load_config", return_value=FIX_CFG),
            mock.patch.object(pipeline, "doctor", return_value=([], [])),
            mock.patch.object(pipeline, "parse_target", return_value=SONNET),
            mock.patch.object(pipeline, "route_plan", fake_route),
            mock.patch.object(pipeline, "ensure_plans_excluded"),
            mock.patch.object(pipeline, "git", fake_git),
            mock.patch.object(pipeline.shutil, "copyfile", fake_copy),
            mock.patch.object(pipeline, "plan_info", return_value=info),
            mock.patch.object(pipeline, "add_recalled_learnings"),
            mock.patch.object(pipeline, "add_memory_decisions"),
            mock.patch.object(pipeline.tips, "append_to_plan"),
            mock.patch.object(pipeline, "repo_name", return_value="repo"),
            mock.patch.object(pipeline, "implementer_argv", side_effect=lambda c, t, p: ["x", p]),
            mock.patch.object(pipeline, "run_implementer", fake_run),
            mock.patch.object(pipeline, "set_routing_fields"),
            mock.patch.object(pipeline, "record_score", return_value=""),
            mock.patch.object(pipeline, "record_learning"),
            mock.patch.object(pipeline, "run_review", fake_review),
            mock.patch.object(Path, "read_text", return_value=plan_text),
            mock.patch("sys.stdout", mock.MagicMock()),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            pipeline.main()
        return fixes, reviews_called, routes

    def test_pass_at_round_zero_runs_no_fix_round(self):
        fixes, reviews, _ = self.run_main([verdict("PASS")], fix_commits=())
        self.assertEqual(([], [0]), (fixes, reviews))

    def test_fail_then_pass_is_one_round_same_target(self):
        fixes, reviews, routes = self.run_main([verdict("FAIL"), verdict("PASS")])
        self.assertEqual(1, len(fixes))
        self.assertEqual([0, 1], reviews)
        self.assertEqual([], routes[1:])

    def test_three_fails_escalate_round_two(self):
        fixes, reviews, routes = self.run_main([verdict("FAIL"), verdict("BUILD_FAIL"), verdict("FAIL")])
        self.assertEqual(2, len(fixes))
        self.assertEqual([0, 1, 2], reviews)
        self.assertEqual([False, True], routes)

    def test_forced_target_is_not_escalated(self):
        _, reviews, routes = self.run_main([verdict("FAIL")] * 3, forced=True)
        self.assertEqual([0, 1, 2], reviews)
        self.assertNotIn(True, routes)

    def test_top_size_is_not_escalated(self):
        _, reviews, routes = self.run_main([verdict("FAIL")] * 3, routed_size="XL")
        self.assertEqual([0, 1, 2], reviews)
        self.assertNotIn(True, routes)

    def test_fix_without_commit_stops_the_loop(self):
        fixes, reviews, _ = self.run_main([verdict("FAIL"), verdict("PASS")], fix_commits=(0,))
        self.assertEqual(1, len(fixes))
        self.assertEqual([0], reviews)

    def test_fix_without_commit_after_a_gate_failure_checks_the_gates_again(self):
        fixes, reviews, _ = self.run_main([verdict("TEST_FAIL"), verdict("PASS")], fix_commits=(0,))
        self.assertEqual(1, len(fixes))
        self.assertEqual([0, 1], reviews)

    def test_uncommitted_edits_after_a_gate_failure_stop_the_loop(self):
        fixes, reviews, _ = self.run_main([verdict("TEST_FAIL"), verdict("PASS")], fix_commits=(0,), dirty=True)
        self.assertEqual(1, len(fixes))
        self.assertEqual([0], reviews)


class NotifyTests(unittest.TestCase):
    ON = {"notify": {"enabled": True}}

    def test_disabled_and_non_windows_do_not_call(self):
        with mock.patch.object(notify.subprocess, "run") as run:
            notify.notify("t", "m", {"notify": {"enabled": False}})
            with mock.patch.object(notify.sys, "platform", "linux"):
                notify.notify("t", "m", self.ON)
        run.assert_not_called()

    def test_title_and_message_go_through_env_truncated(self):
        long = "x" * (notify.MESSAGE_CHARS + 50)
        with mock.patch.object(notify.sys, "platform", "win32"), mock.patch.object(
                notify.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
            notify.notify("my $title", long, self.ON)
        command = run.call_args.args[0]
        self.assertNotIn("my $title", " ".join(command))
        env = run.call_args.kwargs["env"]
        self.assertEqual("my $title", env["ROUTER_TOAST_TITLE"])
        self.assertEqual(notify.MESSAGE_CHARS, len(env["ROUTER_TOAST_MESSAGE"]))

    def test_failures_only_warn(self):
        for outcome in ({"side_effect": subprocess.TimeoutExpired("powershell", 1)},
                        {"return_value": mock.Mock(returncode=1, stderr="boom")}):
            err = io.StringIO()
            with mock.patch.object(notify.sys, "platform", "win32"), \
                    mock.patch.object(notify.subprocess, "run", **outcome), mock.patch("sys.stderr", err):
                notify.notify("t", "m", self.ON)
            self.assertIn("warning: notification failed", err.getvalue())

    def run_main(self, run_mock, argv):
        with mock.patch.object(pipeline, "run", run_mock), mock.patch.object(pipeline, "notify") as sent, \
                mock.patch.object(pipeline, "load_config", return_value=self.ON), \
                mock.patch.object(sys, "argv", ["pipeline.py", *argv]):
            try:
                pipeline.main()
            except SystemExit as stop:
                return sent, stop
        return sent, None

    def test_stop_notifies_once_and_reraises(self):
        sent, stop = self.run_main(mock.Mock(side_effect=SystemExit("doctor failed\nmore")), ["a/b.md", "--base", "main"])
        self.assertEqual("doctor failed\nmore", stop.code)
        sent.assert_called_once()
        self.assertEqual(("model-router: b STOPPED", "doctor failed"), sent.call_args.args[:2])

    def test_exit_zero_not_reported(self):
        sent, _ = self.run_main(mock.Mock(side_effect=SystemExit(0)), ["b.md", "--base", "main"])
        sent.assert_not_called()

    def test_dry_run_does_not_notify_and_pass_does(self):
        sent, _ = self.run_main(mock.Mock(return_value=None), ["b.md", "--base", "main", "--dry-run"])
        sent.assert_not_called()
        sent, _ = self.run_main(mock.Mock(return_value=("PASS", "branch ai/b")), ["b.md", "--base", "main"])
        self.assertEqual(("model-router: b PASS", "branch ai/b"), sent.call_args.args[:2])


class RepoCommandsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "app"
        self.repo.mkdir()
        patcher = mock.patch.object(repo_commands, "REPOS", self.root / "repos.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def git_repo(self):
        def run(*args, cwd=self.repo):
            subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)
        run("init", "-q", "-b", "main")
        run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        return run

    def test_worktree_plan_cannot_supply_build_when_original_has_none(self):
        import review
        run = self.git_repo()
        (self.repo / ".plans").mkdir()
        (self.repo / ".plans" / "t.md").write_text("# t\n\n## Effort\n- Size: S\n", encoding="utf-8")
        worktree = self.root / "app-t"
        run("worktree", "add", "-q", str(worktree), "-b", "ai/t")
        copy = worktree / ".plans" / "t.md"
        copy.parent.mkdir()
        copy.write_text("# t\n\n## Effort\n- Size: S\n- Build: echo ok\n", encoding="utf-8")
        self.assertIsNone(review.original_plan_info(copy, worktree)["build"])
        self.assertIsNone(review.original_plan_info(self.repo / ".plans" / "t.md", self.repo))

    def test_commands_from_subfolder_detects_at_repo_root(self):
        import route
        self.git_repo()
        (self.repo / "App.sln").write_text("", encoding="utf-8")
        sub = self.repo / "src"
        sub.mkdir()
        args = mock.Mock(repo=str(sub), set_build=None, set_test=None)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            route.cmd_commands(args, {})
        self.assertIn("build: dotnet build App.sln (detected)", out.getvalue())

    def test_detect_by_project_files(self):
        self.assertEqual({"build": None, "test": None}, repo_commands.detect(self.repo))
        (self.repo / "App.sln").write_text("", encoding="utf-8")
        self.assertEqual({"build": "dotnet build App.sln", "test": "dotnet test App.sln"},
                         repo_commands.detect(self.repo))
        (self.repo / "Other.sln").write_text("", encoding="utf-8")
        self.assertEqual({"build": None, "test": None}, repo_commands.detect(self.repo))

    def test_detect_python_npm_and_angular(self):
        py = self.root / "py"
        (py / "tests").mkdir(parents=True)
        (py / "tool.py").write_text("", encoding="utf-8")
        self.assertEqual("python -m unittest discover -s tests", repo_commands.detect(py)["test"])
        npm = self.root / "npm"
        npm.mkdir()
        (npm / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
        self.assertEqual("npm test", repo_commands.detect(npm)["test"])
        (npm / "angular.json").write_text("{}", encoding="utf-8")
        self.assertIsNone(repo_commands.detect(npm)["test"])

    def test_remembered_wins_over_detected(self):
        (self.repo / "App.sln").write_text("", encoding="utf-8")
        repo_commands.remember("app", "build", "make all")
        got = repo_commands.get("app", self.repo)
        self.assertEqual({"build": "make all", "test": "dotnet test App.sln"}, got)

    def test_remember_ignores_empty_and_unchanged(self):
        repo_commands.remember("app", "build", "  ")
        self.assertFalse(repo_commands.REPOS.exists())
        repo_commands.remember("app", "build", "make")
        with mock.patch.object(repo_commands, "save") as save:
            repo_commands.remember("app", "build", "make")
            save.assert_not_called()
        self.assertEqual("make", repo_commands.load()["app"]["build"])

    def test_corrupt_file_warns_and_detection_works(self):
        repo_commands.REPOS.write_text("{not json", encoding="utf-8")
        (self.repo / "App.sln").write_text("", encoding="utf-8")
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            got = repo_commands.get("app", self.repo)
        self.assertEqual("dotnet build App.sln", got["build"])
        self.assertIn("warning", err.getvalue())

    def test_save_oserror_only_warns(self):
        err = io.StringIO()
        with mock.patch.object(repo_commands.os, "replace", side_effect=OSError("denied")),                 mock.patch.object(sys, "stderr", err):
            repo_commands.remember("app", "build", "make")
        self.assertIn("warning", err.getvalue())

    def test_run_review_uses_remembered_build(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)
        git("init", "-b", "main")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        (self.repo / "a.txt").write_text("1", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "init")
        git("checkout", "-b", "work")
        (self.repo / "a.txt").write_text("2", encoding="utf-8")
        git("commit", "-am", "change")
        plan = self.repo / "plan.md"
        plan.write_text("# Plan\n\n## Effort\n- Size: S\n", encoding="utf-8")
        repo_commands.remember("app", "build", "make all")
        with mock.patch.object(review, "load_config", return_value={}), \
                mock.patch.object(review, "build_gate", return_value={"verdict": "BUILD_FAIL"}) as gate:
            review.run_review(plan, "main", 0)
        self.assertEqual("make all", gate.call_args.args[1]["build"])
        with mock.patch.object(review, "run_build", return_value=(True, "")):
            self.assertIsNone(review.build_gate(plan, {"build": "make all2"}, self.repo, "main", 0, {}, "app"))
        self.assertEqual("make all2", repo_commands.load()["app"]["build"])


def completed(code=0, out=""):
    return subprocess.CompletedProcess([], code, out, "")


PLAN = "# My feature\n\n## Goal\nDo the thing.\n\n## Routing\n- Routed size: M\n- CLI: claude\n- Model: sonnet\n"


REPORT = "## Checklist\n1. MET\n\n## Confirmed\n- none\n\nVERDICT: PASS; BUGS: 0\n"


INFO_PR = {"cli": "claude", "model": "sonnet", "routed_size": "M"}


class PrTests(unittest.TestCase):
    def test_summary_stops_before_first_pass_details(self):
        import pr
        report = ("# Review of t.md (round 0)\n\nScope pre-check: ok\n\n## Confirmed\nNone.\n\nVERDICT: PASS; BUGS: 0\n\n"
                  "<details><summary>First-pass review (agy)</summary>\n\n## Checklist\n1. **MET** done\n\n"
                  "## Findings\nnone\n\n</details>\n")
        summary = pr.review_summary(report)
        self.assertNotIn("<details>", summary)
        self.assertNotIn("## Findings", summary)
        self.assertIn("## Checklist\n1. **MET** done", summary)
        self.assertIn("## Confirmed\nNone.", summary)
        self.assertEqual(1, summary.count("VERDICT: PASS; BUGS: 0"))


    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cfg = {"pipeline": {"branchPrefix": "ai/"}}

    def plan_in(self, repo):
        plan = self.root / repo / ".plans" / "t.md"
        plan.parent.mkdir(parents=True)
        plan.write_text(PLAN, encoding="utf-8")
        return plan

    def git_answers(self, top, common):
        def fake(args, cwd):
            return {"--show-toplevel": str(top), "--git-common-dir": str(common)}[args[-1]]
        return fake

    def test_locate_from_main_plan_and_worktree_plan(self):
        main_plan = self.plan_in("repo")
        (self.root / "repo-t").mkdir()
        with mock.patch.object(pr, "git", self.git_answers(self.root / "repo", self.root / "repo" / ".git")), \
                mock.patch.object(pr.subprocess, "run", return_value=completed()):
            self.assertEqual((self.root / "repo-t", self.root / "repo-t" / ".plans" / "t.md", "ai/t"),
                             pr.locate(main_plan, self.cfg))
        wt_plan = self.plan_in("repo-t")
        with mock.patch.object(pr, "git", self.git_answers(self.root / "repo-t", self.root / "repo" / ".git")), \
                mock.patch.object(pr.subprocess, "run", return_value=completed()):
            self.assertEqual(self.root / "repo-t", pr.locate(wt_plan, self.cfg)[0])

    def test_missing_worktree_exits(self):
        main_plan = self.plan_in("repo")
        with mock.patch.object(pr, "git", self.git_answers(self.root / "repo", self.root / "repo" / ".git")):
            with self.assertRaises(SystemExit) as raised:
                pr.locate(main_plan, self.cfg)
        self.assertIn("worktree not found", str(raised.exception))

    def test_missing_branch_exits(self):
        main_plan = self.plan_in("repo")
        (self.root / "repo-t").mkdir()
        with mock.patch.object(pr, "git", self.git_answers(self.root / "repo", self.root / "repo" / ".git")), \
                mock.patch.object(pr.subprocess, "run", return_value=completed(1)):
            with self.assertRaises(SystemExit) as raised:
                pr.locate(main_plan, self.cfg)
        self.assertIn("branch not found", str(raised.exception))

    def test_gh_not_signed_in_exits(self):
        with mock.patch.object(pr.subprocess, "run", return_value=completed(1)):
            with self.assertRaises(SystemExit) as raised:
                pr.check_gh(self.root)
        self.assertEqual("GitHub CLI is not signed in: run 'gh auth login' first", str(raised.exception))

    def test_non_github_origin_exits(self):
        with mock.patch.object(pr.subprocess, "run", return_value=completed()), \
                mock.patch.object(pr, "git", return_value="https://dev.azure.com/x/y\n"):
            with self.assertRaises(SystemExit) as raised:
                pr.check_gh(self.root)
        self.assertEqual("only GitHub remotes are supported (origin is https://dev.azure.com/x/y)", str(raised.exception))

    def test_commit_review_path_matches_code_review_naming(self):
        (self.root / "my-repo-x-abcdef1.md").write_text("  saved review ", encoding="utf-8")
        answers = {"HEAD": "abcdef123456\n", "--show-toplevel": "D:/work/my.repo-x\n"}
        with mock.patch.object(pr, "REVIEWS_DIR", self.root), \
                mock.patch.object(pr, "git", lambda args, cwd: answers[args[-1]]):
            self.assertEqual("saved review", pr.commit_review(self.root))
        (self.root / "my-repo-x-abcdef1.md").unlink()
        with mock.patch.object(pr, "REVIEWS_DIR", self.root), \
                mock.patch.object(pr, "git", lambda args, cwd: answers[args[-1]]):
            self.assertIsNone(pr.commit_review(self.root))

    def test_body_has_sections_and_no_attribution(self):
        body = pr.pr_body(PLAN, REPORT, "commit says ok", INFO_PR, "abcdef1", "0.9")
        for text in ("## Goal\nDo the thing.", "## Confirmed\n- none", "VERDICT: PASS", "commit says ok",
                     "- CLI: claude", "- Model: sonnet", "- Routed size: M", "- Score: 0.9"):
            self.assertIn(text, body)
        self.assertNotIn("Co-Authored-By", body)

    def test_body_fallbacks_and_limits(self):
        body = pr.pr_body("# T\n", None, None, INFO_PR, "abcdef1")
        self.assertIn(pr.NO_REVIEW, body)
        self.assertIn("No commit review saved for abcdef1.", body)
        self.assertNotIn("## Goal", body)
        self.assertLessEqual(len(pr.pr_body(PLAN, "## Confirmed\n" + "x" * 100000, None, INFO_PR)), pr.BODY_MAX)
        self.assertEqual(pr.TITLE_MAX, len(pr.pr_title("# " + "a" * 100, "t")))
        self.assertEqual("t", pr.pr_title("no heading", "t"))

    def run_main(self, pr_url, extra=()):
        plan = self.root / "t.md"
        plan.write_text(PLAN, encoding="utf-8")
        calls, git_calls = [], []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ["gh", "pr", "view"]:
                return completed(0 if pr_url else 1, (pr_url or "") + "\n")
            if argv[:3] == ["gh", "pr", "create"]:
                return completed(0, "https://github.com/o/r/pull/9\n")
            return completed()

        with mock.patch.object(pr, "load_config", return_value=self.cfg), \
                mock.patch.object(pr, "locate", return_value=(self.root, plan, "ai/t")), \
                mock.patch.object(pr, "ensure_commits"), mock.patch.object(pr, "check_gh"), \
                mock.patch.object(pr, "commit_review", return_value=None), \
                mock.patch.object(pr, "git", lambda args, cwd: git_calls.append(args) or "abcdef123\n"), \
                mock.patch.object(pr.subprocess, "run", fake_run), \
                mock.patch.object(sys, "argv", ["pr.py", str(plan), "--base", "master", *extra]), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            pr.main()
        return calls, [g for g in git_calls if g[0] == "push"], out.getvalue()

    def test_existing_pr_updates_body_and_creates_nothing(self):
        calls, _, out = self.run_main("https://github.com/o/r/pull/1")
        self.assertIn("https://github.com/o/r/pull/1", out)
        self.assertFalse([c for c in calls if c[:3] == ["gh", "pr", "create"]])
        edit = [c for c in calls if c[:3] == ["gh", "pr", "edit"]]
        self.assertEqual(1, len(edit))
        self.assertIn("--body-file", edit[0])

    def test_followup_commits_after_review_appear_in_pr_body(self):
        report_file = self.root / "t.review.md"
        report_file.write_text(REPORT, encoding="utf-8")
        os.utime(report_file, (1000, 1000))
        log_out = "900\tabc1234\tinitial impl\n1000\tdef5678\tat review time\n1200\t74e831d\tfix medium bug\n"
        with mock.patch.object(pr, "git", return_value=log_out):
            followups = pr.followup_commits(self.root, "master", report_file)
        self.assertEqual(["- `74e831d` fix medium bug"], followups)
        body = pr.pr_body(PLAN, REPORT, None, INFO_PR, "74e831d", "0.9", followups)
        self.assertIn("## Follow-up commits (after review)\n- `74e831d` fix medium bug", body)
        body_none = pr.pr_body(PLAN, REPORT, None, INFO_PR, "74e831d", "0.9", [])
        self.assertNotIn("## Follow-up commits (after review)", body_none)

    def test_new_pr_is_created_as_draft(self):
        calls, pushes, out = self.run_main(None)
        create = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
        self.assertEqual(1, len(create))
        self.assertIn("--draft", create[0])
        self.assertEqual(1, len(pushes))
        self.assertIn("pull/9", out)

    def test_dry_run_does_not_push(self):
        calls, pushes, out = self.run_main(None, ["--dry-run"])
        self.assertEqual([], pushes)
        self.assertFalse([c for c in calls if c[:2] == ["gh", "pr"]])
        self.assertIn("origin ai/t", out)


class FailingTestNamesTests(unittest.TestCase):
    XUNIT_BASE = ("[xUnit.net 00:00:04.11]     Ns.Tests.Monthly [FAIL]\n"
                  "[xUnit.net 00:00:24.70]     Ns.Arch.Rule(ruleId: \"NET10\") [FAIL]\n"
                  "[xUnit.net 00:00:24.71]     Ns.Arch.Rule(ruleId: \"NET11\") [FAIL]\n"
                  "Failed!  - Failed:     1, Passed:   104, Skipped:     0, Total:   105\n"
                  "Failed!  - Failed:     2, Passed:    35, Skipped:     0, Total:    37\n")
    XUNIT_CHANGE = ("[xUnit.net 00:00:04.11]     Ns.Tests.Monthly [FAIL]\n"
                    "  Failed Ns.Tests.Monthly [24 ms]\n"
                    "Failed!  - Failed:     1, Passed:   105, Skipped:     0, Total:   106\n")

    def test_names_from_xunit_and_vstest_lines_count_once(self):
        self.assertEqual({"Ns.Tests.Monthly"}, review.failing_tests(self.XUNIT_CHANGE))

    def test_fewer_failures_than_base_adds_none(self):
        self.assertEqual([], review.new_failures(self.XUNIT_CHANGE, self.XUNIT_BASE))

    def test_a_test_failing_only_with_the_change_is_new(self):
        change = "FAILED tests/test_a.py::test_new - assert 1\nFAILED tests/test_a.py::test_old\n=== 2 failed, 9 passed ==="
        base = "FAILED tests/test_a.py::test_old\n=== 1 failed, 10 passed ==="
        self.assertEqual(["tests/test_a.py::test_new"], review.new_failures(change, base))

    def test_errored_or_aborted_runs_give_none(self):
        pytest = "FAILED tests/test_a.py::test_old\nERROR tests/test_b.py::test_x\n=== 1 failed, 5 passed, 1 error ==="
        self.assertIsNone(review.failing_tests(pytest))
        dotnet = "  Ns.A [FAIL]\nThe active test run was aborted. Reason: Test host process crashed\nFailed!  - Failed:     1, Passed: 3,"
        self.assertIsNone(review.failing_tests(dotnet))
        self.assertEqual({"Ns.A"}, review.failing_tests("    0 Error(s)\n  Ns.A [FAIL]\nFailed!  - Failed:     1, Passed: 3,"))

    def test_unknown_names_or_a_short_count_give_none(self):
        self.assertIsNone(review.failing_tests("Build FAILED.\n1 error"))
        self.assertIsNone(review.failing_tests("  Ns.A [FAIL]\nFailed!  - Failed:     2, Passed: 1,"))
        self.assertIsNone(review.new_failures(self.XUNIT_CHANGE, "error CS1002"))


class TestGateTests(unittest.TestCase):
    CFG = {"gates": {"testTimeoutSeconds": 5}}

    def test_base_failures_alone_pass_the_gate(self):
        change = FailingTestNamesTests.XUNIT_CHANGE
        with mock.patch.object(review, "run_build", return_value=(False, change)), \
                mock.patch.object(review, "baseline_passes", return_value=(False, FailingTestNamesTests.XUNIT_BASE)), \
                mock.patch.object(review.repo_commands, "get", return_value={"build": None, "test": None}), \
                mock.patch.object(review, "record_score") as score, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            result = review.test_gate(self.plan, {"test": "dotnet test", "model": "m"}, self.repo, "master", 0,
                                      self.CFG, "repo")
        self.assertIsNone(result)
        score.assert_not_called()
        self.assertIn("none is new", out.getvalue())

    def test_a_new_failing_test_keeps_the_fix_round(self):
        change = FailingTestNamesTests.XUNIT_CHANGE.replace("Ns.Tests.Monthly", "Ns.Tests.New")
        with mock.patch.object(review, "run_build", return_value=(False, change)), \
                mock.patch.object(review, "baseline_passes", return_value=(False, FailingTestNamesTests.XUNIT_BASE)), \
                mock.patch.object(review.repo_commands, "get", return_value={"build": None, "test": None}), \
                mock.patch.object(review, "diff_size", return_value=(1, 1)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            result = review.test_gate(self.plan, {"test": "dotnet test", "model": "m"}, self.repo, "master", 0,
                                      self.CFG, "repo")
        self.assertEqual("TEST_FAIL", result["verdict"])
        self.assertIn("Ns.Tests.New", err.getvalue())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plan = Path(tmp.name) / "task.md"
        self.plan.write_text("# t" + chr(10), encoding="utf-8")
        self.repo = Path(tmp.name)

    def gate(self, info, round_number=0, run=(True, "ok"), remembered=None):
        stored = {"build": None, "test": remembered}
        with mock.patch.object(review, "run_build", return_value=run) as run_build,                 mock.patch.object(review.repo_commands, "get", return_value=stored),                 mock.patch.object(review.repo_commands, "remember") as remember,                 mock.patch.object(review, "diff_size", return_value=(2, 10)),                 mock.patch.object(review, "record_score", return_value="scored") as score,                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            result = review.test_gate(self.plan, info, self.repo, "master", round_number, self.CFG, "repo")
        return result, run_build, remember, score, err.getvalue()

    def test_no_command_skips_with_warning(self):
        result, run_build, _, _, err = self.gate({"test": None, "model": "m"})
        self.assertIsNone(result)
        run_build.assert_not_called()
        self.assertIn("test gate skipped", err)

    def test_pass_is_remembered(self):
        result, run_build, remember, _, _ = self.gate({"test": "pytest", "model": "m"})
        self.assertIsNone(result)
        remember.assert_called_once_with("repo", "test", "pytest")
        self.assertEqual(run_build.call_args.args[2], 5)

    def test_fail_round_zero_writes_report_without_score(self):
        result, _, remember, score, _ = self.gate({"test": "pytest", "model": "m"}, 0, (False, "boom"))
        self.assertEqual(result["verdict"], "TEST_FAIL")
        self.assertEqual(result["reviewer"], "test")
        remember.assert_not_called()
        score.assert_not_called()
        report = self.plan.with_name("task.review.md").read_text(encoding="utf-8")
        self.assertIn("Tests failed: `pytest`", report)
        self.assertIn("boom", report)

    def test_fail_last_round_records_score(self):
        result, _, _, score, _ = self.gate({"test": "pytest", "model": "m"}, review.MAX_FIX_ROUNDS, (False, "boom"))
        self.assertEqual(result["verdict"], "TEST_FAIL")
        self.assertEqual(score.call_args.args[1], "fail")
        self.assertEqual(score.call_args.args[7], {"reviewer": "test", "checklist_not_met": 1})

    def test_plan_test_line_wins_over_remembered(self):
        _, run_build, _, _, _ = self.gate({"test": "plan-cmd", "model": "m"}, remembered="old-cmd")
        self.assertEqual(run_build.call_args.args[0], "plan-cmd")

    def test_remembered_used_without_plan_line(self):
        _, run_build, _, _, _ = self.gate({"test": None, "model": "m"}, remembered="old-cmd")
        self.assertEqual(run_build.call_args.args[0], "old-cmd")

    def test_plan_info_reads_test_line(self):
        info = route.plan_info(chr(10).join(["## Effort", "- Size: S", "- Test: python -m pytest -q", ""]))
        self.assertEqual(info["test"], "python -m pytest -q")

    def test_original_plan_test_wins_over_worktree_copy(self):
        original = {"build": "b", "test": "orig-test"}
        info = {"build": "x", "test": "worktree-test", "model": "m"}
        plan = self.plan
        with mock.patch.object(review, "original_plan_info", return_value=original),                 mock.patch.object(review, "git", return_value="diff"),                 mock.patch.object(review, "load_config", return_value=self.CFG),                 mock.patch.object(review, "plan_info", return_value=info),                 mock.patch.object(review, "repo_name", return_value="repo"),                 mock.patch.object(review, "build_gate", return_value=None),                 mock.patch.object(review, "test_gate", return_value={"verdict": "TEST_FAIL"}) as gate:
            result = review.run_review(plan, "master", 0)
        self.assertEqual(result["verdict"], "TEST_FAIL")
        self.assertEqual(gate.call_args.args[1]["test"], "orig-test")

    def test_build_failure_skips_test_gate(self):
        info = {"build": "b", "test": "t", "model": "m"}
        with mock.patch.object(review, "original_plan_info", return_value=None),                 mock.patch.object(review, "git", return_value="diff"),                 mock.patch.object(review, "load_config", return_value=self.CFG),                 mock.patch.object(review, "plan_info", return_value=info),                 mock.patch.object(review, "repo_name", return_value="repo"),                 mock.patch.object(review, "build_gate", return_value={"verdict": "BUILD_FAIL"}),                 mock.patch.object(review, "test_gate") as gate:
            result = review.run_review(self.plan, "master", 0)
        self.assertEqual(result["verdict"], "BUILD_FAIL")
        gate.assert_not_called()

    def test_pipeline_fix_loop_handles_test_fail(self):
        self.assertIn('"TEST_FAIL"', inspect.getsource(pipeline.run))


class FindingFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        import repo_commands
        self.rc = repo_commands
        patcher = mock.patch.object(repo_commands, "REPOS", self.root / "repos.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_hook_denial_is_never_escalated_to_container(self):
        import container
        self.assertIn("permission denied", container.AUTO_DENIAL_REASONS)
        self.assertNotIn("tool call denied by hook", container.AUTO_DENIAL_REASONS)

    def test_latest_score_matches_repo(self):
        import pr
        records = [{"plan": "t", "model": "m", "repo": "a", "score": 0.5},
                   {"plan": "t", "model": "m", "repo": "b", "score": 0.9}]
        with mock.patch.object(pr, "load_scores", return_value=records):
            self.assertEqual(0.5, pr.latest_score("t", "m", "a"))
            self.assertIsNone(pr.latest_score("t", "m", "c"))

    def test_summary_splits_at_the_first_pass_block_only(self):
        import pr
        report = ("## Confirmed\n- pr.py writes `<details>` literally\n\nVERDICT: PASS; BUGS: 1\n\n"
                  "<details><summary>First-pass review (agy)</summary>\n\n## Checklist\n1. **MET** x\n\n</details>\n")
        summary = pr.review_summary(report)
        self.assertIn("writes `<details>` literally", summary)
        self.assertIn("## Checklist\n1. **MET** x", summary)
        self.assertNotIn("<summary>", summary)

    def test_corrupt_repos_json_is_not_overwritten(self):
        self.rc.REPOS.write_text("{broken", encoding="utf-8")
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.rc.remember("app", "build", "make")
        self.assertEqual("{broken", self.rc.REPOS.read_text(encoding="utf-8"))

    def test_remember_keeps_other_repos_and_forget_clears(self):
        self.rc.remember("a", "build", "make a")
        self.rc.remember("b", "build", "make b")
        self.rc.remember("b", "test", "test b")
        self.rc.forget("b", "build")
        self.assertEqual("make a", self.rc.remembered("a")["build"])
        self.assertNotIn("build", self.rc.remembered("b"))
        self.rc.forget("b", "test")
        self.assertEqual({}, self.rc.remembered("b"))

    def test_held_lock_skips_update(self):
        lock = self.rc.REPOS.with_name("repos.json.lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, fd)
        self.assertTrue(self.rc.try_lock(fd))
        with mock.patch.object(self.rc, "LOCK_WAIT_SECONDS", 0), mock.patch("sys.stderr", new_callable=io.StringIO):
            self.rc.remember("a", "build", "make")
        self.assertFalse(self.rc.REPOS.exists())
        self.rc.unlock(fd, lock)
        self.rc.remember("a", "build", "make")
        self.assertEqual("make", self.rc.remembered("a")["build"])

    def test_real_lock_error_is_reported_at_once(self):
        import errno
        error = OSError(errno.ENOLCK, "No locks available")
        with mock.patch.object(self.rc, "try_lock", side_effect=error), \
                mock.patch.object(self.rc.time, "sleep") as sleep, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.rc.remember("a", "build", "make")
        sleep.assert_not_called()
        self.assertIn("cannot lock", err.getvalue())
        self.assertNotIn("held by another run", err.getvalue())
        self.assertFalse(self.rc.REPOS.exists())

    def test_leftover_lock_file_from_crashed_run_does_not_block(self):
        lock = self.rc.REPOS.with_name("repos.json.lock")
        lock.write_text("", encoding="utf-8")
        old = time.time() - 3600
        os.utime(lock, (old, old))
        with mock.patch.object(self.rc, "LOCK_WAIT_SECONDS", 0):
            self.rc.remember("a", "build", "make")
        self.assertEqual("make", self.rc.remembered("a")["build"])

    def test_replace_retries_a_sharing_violation(self):
        real_replace = os.replace
        calls = []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) < 3:
                raise PermissionError("in use")
            return real_replace(src, dst)
        with mock.patch.object(self.rc.os, "replace", side_effect=flaky), \
                mock.patch.object(self.rc, "SHARING_RETRY_SECONDS", 0):
            self.rc.remember("a", "build", "make")
        self.assertEqual(3, len(calls))
        self.assertEqual("make", self.rc.remembered("a")["build"])

    def test_pipeline_crash_sends_toast(self):
        with mock.patch.object(pipeline, "run", side_effect=RuntimeError("boom")), \
                mock.patch.object(pipeline, "notify") as notify, \
                mock.patch.object(pipeline, "load_config", return_value={}), \
                mock.patch("sys.argv", ["pipeline.py", "t.md", "--base", "master"]):
            with self.assertRaises(RuntimeError):
                pipeline.main()
        notify.assert_called_once_with("model-router: t STOPPED", "RuntimeError: boom", {})


class ContainerTests(unittest.TestCase):
    CONTAINER_CFG = {
        "sizes": ["S", "M", "L", "XL"],
        "headless": {
            "agy": ["agy", "--mode", "auto", "--model", "{model}", "--output-format", "stream-json", "-p", "{prompt}"],
            "claude": ["claude", "-p", "--model", "{model}", "--permission-mode", "auto", "--output-format", "json", "{prompt}"],
        },
        "clis": {"agy": "agy", "claude": "claude"},
        "quota": {"minRemainingPct": 25},
        "tips": {"model": "haiku", "maxPerReview": 3, "maxPerRun": 8},
        "container": {
            "enabled": True,
            "image": "model-router-agy:latest",
            "authVolume": "model-router-agy-auth",
            "agyInstall": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
            "cpus": "4",
            "memory": "8g",
        },
        "pipeline": {
            "branchPrefix": "ai/",
            "timeoutSeconds": 60,
            "prompt": "host prompt {plan}",
            "fixPrompt": "host fix {plan} {report}",
            "containerPrompt": "container prompt {plan}",
            "containerFixPrompt": "container fix {plan} {report}",
        },
        "routes": {
            "M": [
                {"cli": "agy", "model": "gemini-4-carbon-medium", "pool": "Gemini Models"},
                {"cli": "claude", "model": "claude-sonnet-5-5"},
            ]
        },
        "candidates": {"M": []},
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patcher = mock.patch.object(container, "HOST_AUTO_STATE", self.root / "agy-host-auto.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_wrap_argv_isolates_mounts_and_switches_permissions_flags(self):
        wt = self.root / "dir with spaces" / "repo-task"
        wt.mkdir(parents=True)
        raw = [r"C:\Users\me\AppData\Local\agy\bin\agy.exe", "--mode", "auto", "--model", "gemini-4", "-p", "hi"]
        wrapped = container.wrap_argv(self.CONTAINER_CFG, raw, wt, "mr-agy-my-task-0")
        self.assertEqual(["docker", "run", "--rm", "-i"], wrapped[:4])
        self.assertNotIn("--mode", wrapped)
        self.assertNotIn("auto", wrapped)
        self.assertIn("--dangerously-skip-permissions", wrapped)
        self.assertIn("--cap-drop", wrapped)
        self.assertEqual("ALL", wrapped[wrapped.index("--cap-drop") + 1])
        self.assertEqual("no-new-privileges", wrapped[wrapped.index("--security-opt") + 1])
        mounts = [wrapped[i + 1] for i, item in enumerate(wrapped) if item == "-v"]
        self.assertEqual([f"{wt.resolve()}:/work", "model-router-agy-auth:/home/agent/.gemini"], mounts)
        img_idx = wrapped.index("model-router-agy:latest")
        self.assertEqual(["agy", "--dangerously-skip-permissions", "--model", "gemini-4", "-p", "hi"],
                         wrapped[img_idx + 1:])

    def test_container_name_And_login_command(self):
        self.assertEqual("mr-agy-my-task-name-2", container.container_name("My_Task..Name!", 2))
        self.assertEqual(
            ["docker", "run", "--rm", "-it", "-v", "model-router-agy-auth:/home/agent/.gemini",
             "model-router-agy:latest", "agy", "login"],
            container.login_command(self.CONTAINER_CFG),
        )

    def test_docker_status_checks_in_order(self):
        with mock.patch.object(container.shutil, "which", return_value=None):
            self.assertIn("docker CLI not found", container.docker_status(self.CONTAINER_CFG))
        fail = subprocess.CompletedProcess([], 1, "", "err")
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(container.shutil, "which", return_value="docker"):
            with mock.patch.object(container.subprocess, "run", side_effect=[fail]):
                self.assertEqual("Docker Desktop is not running", container.docker_status(self.CONTAINER_CFG))
            with mock.patch.object(container.subprocess, "run", side_effect=[ok, fail]):
                self.assertIn("container build", container.docker_status(self.CONTAINER_CFG))
            with mock.patch.object(container.subprocess, "run", side_effect=[ok, ok, fail]):
                self.assertIn("agy-login", container.docker_status(self.CONTAINER_CFG))
            with mock.patch.object(container.subprocess, "run", side_effect=[ok, ok, ok]):
                self.assertIsNone(container.docker_status(self.CONTAINER_CFG))

    def test_host_auto_denial_falls_back_to_container_and_remembers(self):
        plan = self.root / "repo" / ".plans" / "t.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- Routed size: M\n- CLI: agy\n- Model: gemini-4-carbon-medium\n",
                        encoding="utf-8")
        wt = self.root / "repo-t"
        wt.mkdir()
        denied_run = {"timeout": False, "returncode": 0, "stderr": "", "response": "denied",
                      "data": {"denied_actions": ["cmd"]}, "seconds": 2, "tokens": 10}
        ok_run = {"timeout": False, "returncode": 0, "stderr": "", "response": "done",
                  "data": {}, "seconds": 5, "tokens": 100}

        def fake_git(args, cwd):
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return str(self.root / "repo")
            if args[:2] == ["rev-parse", "--git-common-dir"]:
                return str(self.root / "repo" / ".git")
            if args[:2] == ["rev-list", "--count"]:
                # 0 commits after host denial, 1 commit after container commit_all
                return "1" if container.HOST_AUTO_STATE.is_file() else "0"
            return ""

        args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
        routed = {"size": "M", "target": self.CONTAINER_CFG["routes"]["M"][0], "reasons": ["ok"]}
        with mock.patch.object(pipeline, "git", side_effect=fake_git),                 mock.patch.object(pipeline, "doctor", return_value=([], [])),                 mock.patch.object(pipeline, "route_plan", return_value=routed),                 mock.patch.object(pipeline, "ensure_plans_excluded"),                 mock.patch.object(pipeline, "add_recalled_learnings"),                 mock.patch.object(pipeline, "add_memory_decisions"),                 mock.patch.object(pipeline.tips, "append_to_plan"),                 mock.patch.object(pipeline, "implementer_argv", return_value=["agy", "--mode", "auto"]),                 mock.patch.object(container, "host_auto_key", return_value="win32-19045|1.5.29"),                 mock.patch.object(container, "docker_status", return_value=None),                 mock.patch.object(container, "commit_all", return_value=1) as commit_all,                 mock.patch.object(container, "stop") as stop,                 mock.patch.object(pipeline, "run_implementer", side_effect=[denied_run, ok_run]) as runner,                 mock.patch.object(pipeline, "run_review", return_value={"verdict": "PASS", "bugs": 0, "files": 1,
                                                                        "lines": 5, "reviewer": "claude",
                                                                        "first_confirmed": ""}),                 mock.patch.object(pipeline, "record_learning"):
            verdict, _ = pipeline.run(args, self.CONTAINER_CFG)
        self.assertEqual("PASS", verdict)
        # The saved denial is keyed by machine; check it under the same fake key the run used
        with mock.patch.object(container, "host_auto_key", return_value="win32-19045|1.5.29"):
            self.assertTrue(container.host_auto_denied())
        self.assertEqual(2, runner.call_count)
        self.assertEqual("docker", runner.call_args_list[1].args[1][0])
        commit_all.assert_called_once()
        stop.assert_called_once_with("mr-agy-t-0")

    def test_safety_check_outage_is_not_remembered_as_a_denial(self):
        logs = self.root / "log"
        logs.mkdir()
        outage = "classifier.go:351] autorun: safety gate run failed, asking the user: HTTP 503: No capacity available"
        (logs / "cli-20261215_121222.log").write_text(f"conversation outage-run\n{outage}\n", encoding="utf-8")
        (logs / "cli-20261215_121715.log").write_text("conversation real-denial\nsoft-denying\n", encoding="utf-8")
        with mock.patch.object(container, "AGY_LOGS", logs), \
                mock.patch.object(container, "host_auto_key", return_value="win32-26300|1.5.31"):
            note = container.note_host_auto_denial({"data": {"conversation_id": "outage-run"}})
            self.assertIn("not remembering", note)
            self.assertFalse(container.host_auto_denied())

            # Another run's outage says nothing about this run's denial
            container.note_host_auto_denial({"data": {"conversation_id": "real-denial"}})
            self.assertTrue(container.host_auto_denied())

    def test_denial_without_a_matching_log_is_remembered(self):
        with mock.patch.object(container, "AGY_LOGS", self.root / "missing"), \
                mock.patch.object(container, "host_auto_key", return_value="win32-26300|1.5.31"):
            for data in ({"conversation_id": "x"}, {}):
                container.HOST_AUTO_STATE.unlink(missing_ok=True)
                container.note_host_auto_denial({"data": data})
                self.assertTrue(container.host_auto_denied())

    def test_fix_round_outage_retries_in_container_without_remembering(self):
        plan = self.root / ".plans" / "feat.md"
        plan.parent.mkdir()
        plan.write_text("# feat\n", encoding="utf-8")
        logs = self.root / "log"
        logs.mkdir()
        (logs / "cli-1.log").write_text("outage-run\nsafety gate run failed\n", encoding="utf-8")
        denied = {"timeout": False, "returncode": 0, "stderr": "", "response": "denied", "seconds": 2, "tokens": 10,
                  "data": {"denied_actions": ["cmd"], "conversation_id": "outage-run"}}
        fixed = {**denied, "response": "fixed", "data": {}}
        with mock.patch.object(container, "AGY_LOGS", logs), \
                mock.patch.object(container, "host_auto_key", return_value="win32-26300|1.5.31"), \
                mock.patch.object(pipeline, "git", side_effect=["abc", "0", "1"]), \
                mock.patch.object(pipeline, "reset_worktree") as reset, \
                mock.patch.object(pipeline, "implementer_argv", return_value=["agy", "--mode", "auto"]), \
                mock.patch.object(container, "docker_status", return_value=None), \
                mock.patch.object(container, "commit_all", return_value=1), \
                mock.patch.object(container, "stop"), \
                mock.patch.object(pipeline, "run_implementer", side_effect=[denied, fixed]) as runner, \
                mock.patch.object(pipeline, "run_review", return_value={"verdict": "PASS"}):
            result = pipeline.fix_round(self.CONTAINER_CFG, self.root, plan,
                                        {"cli": "agy", "model": "gemini-4-carbon-medium"}, 1, "master")
            self.assertFalse(container.host_auto_denied())
        self.assertEqual("PASS", result["verdict"])
        self.assertEqual("docker", runner.call_args_list[1].args[1][0])
        reset.assert_called_once_with(self.root, "abc")

    def test_first_run_outage_retries_in_container_without_remembering(self):
        plan = self.root / "repo" / ".plans" / "t.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- Routed size: M\n- CLI: agy\n- Model: gemini-4-carbon-medium\n",
                        encoding="utf-8")
        (self.root / "repo-t").mkdir()
        logs = self.root / "log"
        logs.mkdir()
        (logs / "cli-1.log").write_text("outage-run\nsafety gate run failed\n", encoding="utf-8")
        denied = {"timeout": False, "returncode": 0, "stderr": "", "response": "denied", "seconds": 2, "tokens": 10,
                  "data": {"denied_actions": ["cmd"], "conversation_id": "outage-run"}}
        done = {**denied, "response": "done", "data": {}}
        commit_counts = iter(["0", "1"])  # none after the host denial, one after the container run

        def fake_git(args, cwd):
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return str(self.root / "repo")
            if args[:2] == ["rev-parse", "--git-common-dir"]:
                return str(self.root / "repo" / ".git")
            if args[:2] == ["rev-list", "--count"]:
                return next(commit_counts)
            return ""

        args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
        routed = {"size": "M", "target": self.CONTAINER_CFG["routes"]["M"][0], "reasons": ["ok"]}
        review = {"verdict": "PASS", "bugs": 0, "files": 1, "lines": 5, "reviewer": "claude", "first_confirmed": ""}
        with mock.patch.object(container, "AGY_LOGS", logs), \
                mock.patch.object(container, "host_auto_key", return_value="win32-26300|1.5.31"), \
                mock.patch.object(pipeline, "git", side_effect=fake_git), \
                mock.patch.object(pipeline, "doctor", return_value=([], [])), \
                mock.patch.object(pipeline, "route_plan", return_value=routed), \
                mock.patch.object(pipeline, "ensure_plans_excluded"), \
                mock.patch.object(pipeline, "add_recalled_learnings"), \
                mock.patch.object(pipeline, "add_memory_decisions"), \
                mock.patch.object(pipeline.tips, "append_to_plan"), \
                mock.patch.object(pipeline, "implementer_argv", return_value=["agy", "--mode", "auto"]), \
                mock.patch.object(container, "docker_status", return_value=None), \
                mock.patch.object(container, "commit_all", return_value=1), \
                mock.patch.object(container, "stop"), \
                mock.patch.object(pipeline, "run_implementer", side_effect=[denied, done]) as runner, \
                mock.patch.object(pipeline, "run_review", return_value=review), \
                mock.patch.object(pipeline, "record_learning"):
            verdict, _ = pipeline.run(args, self.CONTAINER_CFG)
            self.assertFalse(container.host_auto_denied())
        self.assertEqual("PASS", verdict)
        self.assertEqual("docker", runner.call_args_list[1].args[1][0])

    def test_docker_unavailable_falls_back_to_claude_unscored(self):
        plan = self.root / "repo" / ".plans" / "t.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- Routed size: M\n- CLI: agy\n- Model: gemini-4-carbon-medium\n",
                        encoding="utf-8")
        (self.root / "repo-t").mkdir()
        ok_claude = {"timeout": False, "returncode": 0, "stderr": "", "response": "done",
                     "data": {}, "seconds": 5, "tokens": 100}

        def fake_git(args, cwd):
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return str(self.root / "repo")
            if args[:2] == ["rev-list", "--count"]:
                return "1"
            return ""

        args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
        routed = {"size": "M", "target": self.CONTAINER_CFG["routes"]["M"][0], "reasons": ["ok"]}
        with mock.patch.object(container, "host_auto_key", return_value="win32-19045|1.5.29"):
            container.remember_host_auto_denied()
            with mock.patch.object(pipeline, "git", side_effect=fake_git),                     mock.patch.object(pipeline, "doctor", return_value=([], [])),                     mock.patch.object(pipeline, "route_plan", return_value=routed),                     mock.patch.object(pipeline, "ensure_plans_excluded"),                     mock.patch.object(pipeline, "add_recalled_learnings"),                     mock.patch.object(pipeline, "add_memory_decisions"),                     mock.patch.object(pipeline.tips, "append_to_plan"),                     mock.patch.object(container, "docker_status", return_value="Docker Desktop is not running"),                     mock.patch.object(pipeline, "implementer_argv", return_value=["claude", "-p"]),                     mock.patch.object(pipeline, "run_implementer", return_value=ok_claude) as runner,                     mock.patch.object(pipeline, "record_score") as score_fn,                     mock.patch.object(pipeline, "run_review", return_value={"verdict": "PASS", "bugs": 0, "files": 1,
                                                                            "lines": 5, "reviewer": "agy",
                                                                            "first_confirmed": ""}),                     mock.patch.object(pipeline, "record_learning"):
                verdict, _ = pipeline.run(args, self.CONTAINER_CFG)
        self.assertEqual("PASS", verdict)
        score_fn.assert_not_called()
        self.assertEqual(["claude", "-p"], runner.call_args.args[1])

    def test_stop_runs_after_timeout_and_after_exception(self):
        target = {"cli": "agy", "model": "gemini-4-carbon-medium"}
        with mock.patch.object(container, "docker_status", return_value=None),                 mock.patch.object(container, "stop") as stop_timeout,                 mock.patch.object(container, "commit_all") as commit_timeout,                 mock.patch.object(pipeline, "run_implementer", return_value={"timeout": True}):
            run, err = pipeline.run_agy_container(self.CONTAINER_CFG, target, self.root, "task", 0, "p", "implementer", "m")
        self.assertTrue(run["timeout"])
        self.assertIsNone(err)
        stop_timeout.assert_called_once_with("mr-agy-task-0")
        commit_timeout.assert_not_called()

        with mock.patch.object(container, "docker_status", return_value=None),                 mock.patch.object(container, "stop") as stop_err,                 mock.patch.object(pipeline, "run_implementer", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                pipeline.run_agy_container(self.CONTAINER_CFG, target, self.root, "task", 1, "p", "fix round 1", "m")
        stop_err.assert_called_once_with("mr-agy-task-1")

    def test_commit_all_returns_zero_when_clean_and_one_when_dirty(self):
        repo = self.root / "gitrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"],
                       cwd=repo, check=True)
        self.assertEqual(0, container.commit_all(repo, "nothing"))
        (repo / "hello.txt").write_text("hi" + chr(10), encoding="utf-8")
        with mock.patch.object(subprocess, "run", wraps=subprocess.run):
            subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
        self.assertEqual(1, container.commit_all(repo, "added hello"))
        self.assertEqual(0, container.commit_all(repo, "clean again"))

    def test_fix_round_with_agy_uses_container_when_remembered_and_claude_unchanged(self):
        plan = self.root / ".plans" / "feat.md"
        plan.parent.mkdir()
        plan.write_text("# feat" + chr(10), encoding="utf-8")
        ok_run = {"timeout": False, "returncode": 0, "stderr": "", "response": "fixed", "data": {}, "seconds": 3, "tokens": 20}
        with mock.patch.object(container, "host_auto_key", return_value="win32-19045|1.5.29"):
            container.remember_host_auto_denied()
            with mock.patch.object(pipeline, "git", side_effect=["abc", "1"]),                     mock.patch.object(container, "docker_status", return_value=None),                     mock.patch.object(container, "commit_all", return_value=1) as commit_all,                     mock.patch.object(container, "stop") as stop,                     mock.patch.object(pipeline, "run_implementer", return_value=ok_run) as runner,                     mock.patch.object(pipeline, "run_review", return_value={"verdict": "PASS"}):
                res = pipeline.fix_round(self.CONTAINER_CFG, self.root, plan,
                                         {"cli": "agy", "model": "gemini-4-carbon-medium"}, 1, "master")
        self.assertEqual({"verdict": "PASS", "learned": None}, res)
        self.assertEqual("docker", runner.call_args.args[1][0])
        commit_all.assert_called_once_with(self.root, "feat: fix round 1 by agy/gemini-4-carbon-medium (container)")
        stop.assert_called_once_with("mr-agy-feat-1")

        # Claude path is untouched
        with mock.patch.object(pipeline, "git", side_effect=["abc", "1"]),                 mock.patch.object(container, "docker_status") as dstatus,                 mock.patch.object(pipeline, "implementer_argv", return_value=["claude", "-p", "fix"]),                 mock.patch.object(pipeline, "run_implementer", return_value=ok_run) as crunner,                 mock.patch.object(pipeline, "run_review", return_value={"verdict": "PASS"}):
            cres = pipeline.fix_round(self.CONTAINER_CFG, self.root, plan,
                                      {"cli": "claude", "model": "claude-sonnet-5-5"}, 1, "master")
        self.assertEqual({"verdict": "PASS", "learned": None}, cres)
        dstatus.assert_not_called()
        self.assertEqual(["claude", "-p", "fix"], crunner.call_args.args[1])

    def test_doctor_warns_when_container_unavailable(self):
        with mock.patch.object(route.shutil, "which", return_value="agy"),                 mock.patch.object(route, "quota_remaining", return_value={"Gemini Models": 80}),                 mock.patch.object(container, "docker_status", return_value="image model-router-agy:latest not found"):
            warnings = route.check_agy(self.CONTAINER_CFG)
        self.assertEqual(1, len(warnings))
        self.assertIn("agy container unavailable:", warnings[0])


class LandTests(unittest.TestCase):
    """Real temp git repo: main checkout on master and a worktree on ai/t."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.main = base / "app"
        self.work = base / "app-t"
        self.main.mkdir()
        self.git("init", "-b", "master")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.manifest = self.main / "plugins" / "p" / ".claude-plugin" / "plugin.json"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_bytes(b'{\r\n  "name": "p",\r\n  "version": "1.2.3"\r\n}\r\n')
        (self.main / "plugins" / "p" / "a.txt").write_text("1", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "init")
        self.git("worktree", "add", str(self.work), "-b", "ai/t")
        (self.main / ".git" / "info" / "exclude").write_text(".plans/\n", encoding="utf-8")
        (self.main / ".plans").mkdir()
        (self.main / ".plans" / "t.md").write_text("# T\n", encoding="utf-8")
        self.cfg = {"pipeline": {"branchPrefix": "ai/"}}

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.main, check=True, capture_output=True,
                              text=True).stdout.strip()

    def land(self, *extra):
        args = argparse_namespace(extra)
        with mock.patch.object(Path, "cwd", return_value=self.main),                 mock.patch.object(repo_commands, "REPOS", self.main.parent / "repos.json"),                 mock.patch.object(land, "run_build", return_value=(True, "")),                 mock.patch("notify.notify"):
            land.run(args, self.cfg)

    def feature(self, path="plugins/p/a.txt", text="2"):
        target = self.work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self.git("add", ".", cwd=self.work)
        self.git("commit", "-m", "feature", cwd=self.work)

    def version(self):
        return self.manifest.read_bytes()

    def test_clean_run_lands_and_bumps_minor(self):
        self.feature()
        (self.work / "tests").mkdir()
        (self.work / "tests" / "test_a.py").write_text("x", encoding="utf-8")
        self.land("--no-install")
        self.assertIn(b'"version": "1.3.0"\r\n', self.version())
        self.assertEqual("2", (self.main / "plugins" / "p" / "a.txt").read_text(encoding="utf-8"))
        self.assertIn("tests: t", self.git("log", "--format=%s", "master"))
        self.assertFalse(self.work.exists())
        self.assertEqual("", self.git("branch", "--list", "ai/t"))

    def test_patch_flag_raises_patch(self):
        self.feature()
        self.land("--patch", "--no-install")
        self.assertIn(b'"version": "1.2.4"', self.version())

    def test_repo_without_plugin_json_lands_without_bump(self):
        self.manifest.unlink()
        self.git("commit", "-am", "drop manifest")
        self.git("merge", "master", cwd=self.work)
        self.feature()
        self.land("--no-install")
        self.assertNotIn("land t", self.git("log", "--format=%s", "master"))
        self.assertEqual("feature", self.git("log", "-1", "--format=%s", "master"))

    def test_non_version_conflict_aborts_and_keeps_target(self):
        self.feature(text="branch")
        (self.main / "plugins" / "p" / "a.txt").write_text("main", encoding="utf-8")
        self.git("commit", "-am", "main change")
        before = self.git("rev-parse", "master")
        with self.assertRaises(SystemExit) as raised:
            self.land("--no-install")
        self.assertEqual(land.CONFLICT_EXIT, raised.exception.code)
        self.assertEqual(before, self.git("rev-parse", "master"))
        self.assertEqual("", self.git("status", "--porcelain", cwd=self.work))
        self.assertTrue(self.work.exists())

    def test_plugin_json_conflict_takes_target_then_bumps_once(self):
        self.manifest.write_bytes(b'{\r\n  "name": "p",\r\n  "version": "1.2.9"\r\n}\r\n')
        branch_manifest = self.work / "plugins" / "p" / ".claude-plugin" / "plugin.json"
        branch_manifest.write_bytes(b'{\r\n  "name": "p",\r\n  "version": "1.5.0"\r\n}\r\n')
        self.git("commit", "-am", "branch bump", cwd=self.work)
        self.git("commit", "-am", "main bump")
        self.feature()
        self.land("--no-install")
        self.assertIn(b'"version": "1.3.0"', self.version())
        self.assertEqual(1, self.git("log", "--format=%s", "master").count("land t"))

    def test_lock_file_stops_before_any_git_change(self):
        self.feature()
        git_dir = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.work))
        (git_dir / "agent-session.lock").write_text("other", encoding="utf-8")
        before = self.git("rev-parse", "master")
        with self.assertRaises(SystemExit):
            self.land("--no-install")
        self.assertEqual(before, self.git("rev-parse", "master"))
        self.assertTrue(self.work.exists())

    def test_install_runs_claude_plugin_commands(self):
        (self.main / ".claude-plugin").mkdir()
        (self.main / ".claude-plugin" / "marketplace.json").write_text('{"name": "mk"}', encoding="utf-8")
        calls = []
        with mock.patch.object(land.subprocess, "run", side_effect=lambda argv, **kw: calls.append(argv) or completed(0, "ok")):
            land.install(self.main, ["p"])
        self.assertEqual([["claude", "plugin", "marketplace", "update", "mk"],
                          ["claude", "plugin", "update", "p@mk"]], calls)

    def test_target_checked_out_in_another_folder_is_left_alone(self):
        self.feature()
        self.git("checkout", "-b", "dev")
        other = self.main.parent / "app-other"
        self.git("worktree", "add", str(other), "master")
        before = self.git("rev-parse", "master")
        with self.assertRaises(SystemExit) as raised:
            self.land("--no-install")
        self.assertIn("is ready", str(raised.exception.code))
        self.assertEqual(before, self.git("rev-parse", "master"))

    def test_branch_deleted_when_main_repo_is_on_another_branch(self):
        self.feature()
        self.git("checkout", "-b", "dev")
        self.land("--no-install")
        self.assertEqual("feature", self.git("log", "-1", "--format=%s", "master~1"))
        self.assertEqual("", self.git("branch", "--list", "ai/t"))

    def test_saved_test_patch_keeps_binary_and_crlf(self):
        tests = self.work / "tests"
        tests.mkdir()
        (tests / "test_a.py").write_bytes(b"a = 1\r\nb = 2\r\n")
        self.git("add", ".", cwd=self.work)
        self.git("commit", "-m", "add test", cwd=self.work)
        (tests / "test_a.py").write_bytes(b"a = 1\r\nb = 3\r\n")
        (tests / "fixture.bin").write_bytes(bytes(range(256)))
        patch = land.save_test_patch(self.main, self.work, ["tests/test_a.py", "tests/fixture.bin"], "t")
        self.assertEqual("", self.git("status", "--porcelain", cwd=self.work))
        self.assertTrue((tests / "test_a.py").exists())
        self.git("apply", str(patch), cwd=self.work)
        self.assertEqual(b"a = 1\r\nb = 3\r\n", (tests / "test_a.py").read_bytes())
        self.assertEqual(bytes(range(256)), (tests / "fixture.bin").read_bytes())

    def test_each_plugin_gets_its_own_version_in_the_message(self):
        second = self.main / "plugins" / "q" / ".claude-plugin" / "plugin.json"
        second.parent.mkdir(parents=True)
        second.write_bytes(b'{"name": "q", "version": "2.4.0"}')
        self.git("add", ".")
        self.git("commit", "-m", "add q")
        self.git("merge", "master", cwd=self.work)
        self.feature()
        self.feature("plugins/q/b.txt")
        versions = land.bump_version(self.work, "master", False, "t")
        self.assertEqual({"p": "1.3.0", "q": "2.5.0"}, versions)
        self.assertEqual("p 1.3.0, q 2.5.0: land t", self.git("log", "-1", "--format=%s", cwd=self.work))

    def test_rerun_after_stop_does_not_fail_on_empty_bump(self):
        self.feature()
        self.assertEqual({"p": "1.3.0"}, land.bump_version(self.work, "master", False, "t"))
        head = self.git("rev-parse", "HEAD", cwd=self.work)
        self.assertEqual({"p": "1.3.0"}, land.bump_version(self.work, "master", False, "t"))
        self.assertEqual(head, self.git("rev-parse", "HEAD", cwd=self.work))

    def test_branch_deleted_when_worktree_folder_cannot_be_removed(self):
        self.feature()
        real_run = land.subprocess.run

        def remove_unregisters_but_fails(argv, **kwargs):
            if argv[:3] == ["git", "worktree", "remove"]:
                real_run(["git", "worktree", "remove", argv[3]], **kwargs)
                self.work.mkdir()
                return subprocess.CompletedProcess(argv, 1, "", "error: failed to delete: Permission denied")
            return real_run(argv, **kwargs)
        with mock.patch.object(land.subprocess, "run", side_effect=remove_unregisters_but_fails):
            self.land("--no-install")
        self.assertEqual("", self.git("branch", "--list", "ai/t"))

    def test_saved_patch_ignores_diff_color_config(self):
        self.git("config", "color.diff", "always")
        tests = self.work / "tests"
        tests.mkdir()
        (tests / "test_a.py").write_text("x = 1\n", encoding="utf-8")
        patch = land.save_test_patch(self.main, self.work, ["tests/test_a.py"], "t")
        self.assertNotIn(b"\x1b[", patch.read_bytes())
        self.git("apply", str(patch), cwd=self.work)


def argparse_namespace(extra):
    import argparse
    parser = argparse.ArgumentParser()
    land.add_arguments(parser)
    return parser.parse_args(["t", *extra])


class BaselineTests(unittest.TestCase):
    FAILING = 'python -c "import sys; sys.exit(1)"'
    BAD_FILE = 'python -c "import os, sys; sys.exit(1 if os.path.exists(\'bad.txt\') else 0)"'
    CFG = {"gates": {"testTimeoutSeconds": 60}}

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        (self.repo / "a.txt").write_text("a", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        self.git("checkout", "-q", "-b", "change")
        (self.repo / "bad.txt").write_text("b", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "change")
        self.plan = self.root / "task.md"
        self.plan.write_text("# t", encoding="utf-8")
        patcher = mock.patch.object(route, "DATA", self.root / "data")
        patcher.start()
        self.addCleanup(patcher.stop)

    def build_gate(self, command, round_number=review.MAX_FIX_ROUNDS):
        info = {"build": command, "model": "m"}
        with mock.patch.object(review, "record_score", return_value="scored") as score, \
                mock.patch.object(review.repo_commands, "remember"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = review.build_gate(self.plan, info, self.repo, "master", round_number, self.CFG, "repo")
        return result, score

    def worktrees(self):
        out = subprocess.run(["git", "worktree", "list"], cwd=self.repo, capture_output=True, text=True).stdout
        return out.strip().splitlines()

    def test_change_and_base_fail_is_baseline_fail_unscored_with_both_outputs(self):
        result, score = self.build_gate(self.FAILING)
        self.assertEqual("BASELINE_FAIL", result["verdict"])
        self.assertEqual("build", result["reviewer"])
        score.assert_not_called()
        report = self.plan.with_name("task.review.md").read_text(encoding="utf-8")
        self.assertIn("Already failing on the base commit", report)
        self.assertIn("Base output:", report)
        self.assertIn("Output with the change:", report)

    def test_base_passes_change_fails_is_build_fail(self):
        result, score = self.build_gate(self.BAD_FILE, 0)
        self.assertEqual("BUILD_FAIL", result["verdict"])
        score.assert_not_called()

    def test_second_check_uses_cache_and_runs_nothing_on_base(self):
        real = review.run_build
        with mock.patch.object(review, "run_build", side_effect=real) as run_build:
            first = review.baseline_passes(self.BAD_FILE, self.repo, "master", 60)
            second = review.baseline_passes(self.BAD_FILE, self.repo, "master", 60)
        self.assertIs(first[0], True)
        self.assertIs(second[0], True)
        self.assertEqual(1, run_build.call_count)
        self.assertTrue((route.DATA / "baseline.json").is_file())

    def test_base_failure_is_never_cached(self):
        real = review.run_build
        with mock.patch.object(review, "run_build", side_effect=real) as run_build:
            first = review.baseline_passes(self.FAILING, self.repo, "master", 60)
            second = review.baseline_passes(self.FAILING, self.repo, "master", 60)
        self.assertIs(first[0], False)
        self.assertIs(second[0], False)
        self.assertEqual(2, run_build.call_count)
        self.assertFalse((route.DATA / "baseline.json").exists())

    def test_dependency_folder_inside_another_ignored_folder_is_found(self):
        (self.repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "build" / "web" / "node_modules").mkdir(parents=True)
        (self.repo / "build" / "web" / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        self.assertEqual(["build/web/node_modules/"], review.local_setup(self.repo))

    def test_non_ascii_dependency_path_is_found(self):
        (self.repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "café" / "node_modules").mkdir(parents=True)
        (self.repo / "café" / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        self.assertEqual(["café/node_modules/"], review.local_setup(self.repo))

    def test_search_stops_at_depth_limit_and_skips_git(self):
        (self.repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        deep = self.repo / "build" / "a" / "b" / "c" / "d" / "node_modules"
        deep.mkdir(parents=True)
        (deep / "x.js").write_text("x", encoding="utf-8")
        (self.repo / "build" / ".git" / "node_modules").mkdir(parents=True)
        self.assertEqual([], review.local_setup(self.repo))

    def test_ignored_env_file_counts_as_local_setup(self):
        (self.repo / ".gitignore").write_text(".env\n.env.*\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "api").mkdir()
        (self.repo / "api" / ".env.local").write_text("K=v", encoding="utf-8")
        self.assertEqual(["api/.env.local"], review.local_setup(self.repo))

    def test_base_failing_differently_keeps_the_fix_round(self):
        command = 'python -c "import os, sys; print(\'new\' if os.path.exists(\'bad.txt\') else \'old\'); sys.exit(1)"'
        result, score = self.build_gate(command, 0)
        self.assertEqual("BUILD_FAIL", result["verdict"])

    def test_dotnet_failure_in_two_checkouts_compares_equal(self):
        def build(root, elapsed):
            return (f"{root}\\src\\Api\\Program.cs(12,5): error CS1002: ; expected [{root}\\src\\Api\\Api.csproj]\n"
                    f"Build FAILED.\n    1 Error(s)\nTime Elapsed {elapsed}\n  Total time: 1.2345 Seconds\n")
        change_root = self.root / "work" / "repo"
        base_root = self.root / "data" / "baseline" / "tmpab12"
        change = review.comparable(build(change_root.as_posix().replace("/", "\\"), "00:00:03.27"), change_root)
        base = review.comparable(build(base_root.as_posix().replace("/", "\\").lower(), "00:00:05.91"), base_root)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(review.same_failure(change, base, "build"))

    def test_root_is_masked_as_given_and_resolved(self):
        given = self.root / "links" / "work"
        real = self.root / "real" / "work"
        given_bs = given.as_posix().replace("/", "\\")
        with mock.patch.object(Path, "resolve", return_value=real):
            out = review.comparable(f"{given_bs}\\a.cs(1): error\n{real.as_posix()}/b.cs(2): error", given)
        self.assertEqual("<root>/a.cs(1): error\n<root>/b.cs(2): error", out)

    def test_cut_short_first_line_is_dropped(self):
        output = "x" * (review.BUILD_OUTPUT_CHARS - 6) + "\nerror"
        self.assertEqual("error", review.comparable(output, self.repo))

    def test_same_failure_ignores_durations(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(review.same_failure("Ran 3 tests in 1.20s\nFAILED", "Ran 3 tests in 0.98s\nFAILED", "tests"))
            self.assertFalse(review.same_failure("FAILED (failures=2)", "FAILED (failures=1)", "tests"))

    def test_failed_cache_write_warns_and_keeps_the_answer(self):
        with mock.patch.object(review.os, "replace", side_effect=PermissionError("in use")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            passed, _ = review.baseline_passes(self.BAD_FILE, self.repo, "master", 60)
        self.assertIs(passed, True)
        self.assertIn("baseline answer not cached", err.getvalue())
        self.assertEqual([], [p.name for p in route.DATA.glob(".baseline-*")])

    def test_base_failure_is_unknown_when_checkout_has_dependency_folders(self):
        (self.repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "web" / "node_modules").mkdir(parents=True)
        (self.repo / "web" / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            passed, _ = review.baseline_passes(self.FAILING, self.repo, "master", 60)
        self.assertIsNone(passed)
        self.assertIn("web/node_modules/", err.getvalue())
        result, score = self.build_gate(self.FAILING, 0)
        self.assertEqual("BUILD_FAIL", result["verdict"])

    def test_unknown_when_no_merge_base_and_not_cached(self):
        with contextlib.redirect_stderr(io.StringIO()):
            passed, _ = review.baseline_passes(self.FAILING, self.repo, "no-such-branch", 60)
        self.assertIsNone(passed)
        self.assertFalse((route.DATA / "baseline.json").exists())

    def test_timeout_on_base_is_unknown_and_not_cached(self):
        with mock.patch.object(review, "run_build", return_value=(False, "`x` timed out after 7s")), \
                contextlib.redirect_stderr(io.StringIO()):
            passed, _ = review.baseline_passes("x", self.repo, "master", 7)
        self.assertIsNone(passed)
        self.assertFalse((route.DATA / "baseline.json").exists())

    def test_no_temp_worktree_is_left_behind(self):
        review.baseline_passes(self.FAILING, self.repo, "master", 60)
        self.assertEqual(1, len(self.worktrees()))
        self.assertEqual([], list((route.DATA / "baseline").iterdir()))

    def test_pipeline_baseline_fail_runs_no_fix_round_and_no_learning(self):
        cfg = ContainerTests.CONTAINER_CFG
        plan = self.root / "main" / ".plans" / "t.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- Routed size: M\n- CLI: claude\n"
                        "- Model: claude-sonnet-5-5\n", encoding="utf-8")
        (self.root / "main-t").mkdir()
        ok_claude = {"timeout": False, "returncode": 0, "stderr": "", "response": "done",
                     "data": {}, "seconds": 5, "tokens": 100}

        def fake_git(args, cwd):
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return str(self.root / "main")
            if args[:2] == ["rev-list", "--count"]:
                return "1"
            return ""

        args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
        routed = {"size": "M", "target": cfg["routes"]["M"][1], "reasons": ["ok"]}
        baseline = {"verdict": "BASELINE_FAIL", "bugs": 0, "files": 1, "lines": 5, "reviewer": "build",
                    "first_confirmed": "build already fails on base: b"}
        with mock.patch.object(pipeline, "git", side_effect=fake_git), \
                mock.patch.object(pipeline, "doctor", return_value=([], [])), \
                mock.patch.object(pipeline, "route_plan", return_value=routed), \
                mock.patch.object(pipeline, "ensure_plans_excluded"), \
                mock.patch.object(pipeline, "add_recalled_learnings"), \
                mock.patch.object(pipeline, "add_memory_decisions"), \
                mock.patch.object(pipeline.tips, "append_to_plan"), \
                mock.patch.object(pipeline, "implementer_argv", return_value=["claude", "-p"]), \
                mock.patch.object(pipeline, "run_implementer", return_value=ok_claude), \
                mock.patch.object(pipeline, "record_score"), \
                mock.patch.object(pipeline, "run_review", return_value=baseline), \
                mock.patch.object(pipeline, "fix_round") as fix_round, \
                mock.patch.object(pipeline, "record_learning") as learning, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            verdict, summary = pipeline.run(args, cfg)
        self.assertEqual("BASELINE_FAIL", verdict)
        self.assertIn("already fails build", summary)
        self.assertIn("pipeline done: BASELINE_FAIL", out.getvalue())
        fix_round.assert_not_called()
        learning.assert_not_called()


class LearnedLineTests(unittest.TestCase):
    def test_last_learned_line_is_taken(self):
        text = "Done.\nLearned: old\n\n**Learned:** run `dotnet test --no-build` after the build step.\n"
        self.assertEqual("run `dotnet test --no-build` after the build step", pipeline.learned_line(text))

    def test_inline_code_at_the_ends_is_kept(self):
        self.assertEqual("`npm ci` before `npm test`", pipeline.learned_line("Learned: `npm ci` before `npm test`."))
        self.assertEqual("run `dotnet test --no-build`", pipeline.learned_line("**Learned:** run `dotnet test --no-build`"))

    def test_none_or_missing_gives_nothing(self):
        for text in ("Learned: none", "Learned: None.", "Learned: none (nothing new)", "Learned: N/A",
                     "Learned: nothing", "Learned: `none`", "**Learned:** 'none'", "Learned:",
                     "Learned: None - straightforward change", "Learned: nothing new", "Learned: N/A, trivial task",
                     "Learned: _none_", "Learned: `none.`", "all done", "", None):
            self.assertIsNone(pipeline.learned_line(text))

    def test_lessons_that_start_like_none_are_kept(self):
        self.assertEqual("Nothing in CI runs lint; run npm run lint",
                         pipeline.learned_line("Learned: Nothing in CI runs lint; run npm run lint"))
        self.assertEqual("None of the tests run without --ci", pipeline.learned_line("Learned: None of the tests run without --ci"))
        for lesson in ("`None` and \"\" are both falsy here, use is None", "Nothing's cached between worktrees",
                       "None/null both reach this path", "N/A: config isn't read in CI"):
            self.assertEqual(lesson, pipeline.learned_line("Learned: " + lesson))

    def test_underscores_at_the_ends_are_kept(self):
        self.assertEqual("__dirname is undefined in ESM", pipeline.learned_line("Learned: __dirname is undefined in ESM"))
        self.assertEqual("tests import from package __init__", pipeline.learned_line("**Learned:** tests import from package __init__"))

    def test_bare_line_does_not_take_the_next_line(self):
        self.assertIsNone(pipeline.learned_line("Learned:\nsome unrelated text"))

    def run_pipeline(self, first_run, review, fix_result=None):
        """Run pipeline.run with the implementer and reviews faked; returns the learned argument it recorded."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = root / "main" / ".plans" / "t.md"
            plan.parent.mkdir(parents=True)
            plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- Routed size: M\n- CLI: claude\n"
                            "- Model: claude-sonnet-5-5\n", encoding="utf-8")
            (root / "main-t").mkdir()

            def fake_git(args, cwd):
                if args[:2] == ["rev-parse", "--show-toplevel"]:
                    return str(root / "main")
                return "1" if args[:2] == ["rev-list", "--count"] else ""

            args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
            routed = {"size": "M", "target": {"cli": "claude", "model": "claude-sonnet-5-5"}, "reasons": ["ok"]}
            with mock.patch.object(pipeline, "git", side_effect=fake_git), \
                    mock.patch.object(pipeline, "doctor", return_value=([], [])), \
                    mock.patch.object(pipeline, "route_plan", return_value=routed), \
                    mock.patch.object(pipeline, "ensure_plans_excluded"), \
                    mock.patch.object(pipeline, "add_recalled_learnings"), \
                    mock.patch.object(pipeline, "add_memory_decisions"), \
                    mock.patch.object(pipeline.tips, "append_to_plan"), \
                    mock.patch.object(pipeline, "implementer_argv", return_value=["claude"]), \
                    mock.patch.object(pipeline, "run_implementer", return_value=first_run), \
                    mock.patch.object(pipeline, "run_review", return_value=review), \
                    mock.patch.object(pipeline, "fix_round", return_value=fix_result), \
                    mock.patch.object(pipeline, "record_score", return_value=""), \
                    mock.patch.object(pipeline, "record_learning") as learning, \
                    contextlib.redirect_stdout(io.StringIO()):
                try:
                    pipeline.run(args, cfg=ContainerTests.CONTAINER_CFG)
                except SystemExit:
                    pass
        return learning.call_args.args[6] if len(learning.call_args.args) > 6 else None

    RUN = {"timeout": False, "returncode": 0, "stderr": "", "data": {}, "seconds": 5, "tokens": 100,
           "response": "done\nLearned: first lesson"}
    REVIEW = {"verdict": "PASS", "bugs": 0, "serious_bugs": 0, "files": 1, "lines": 5, "reviewer": "r",
              "first_confirmed": None}

    def test_first_run_lesson_is_recorded(self):
        self.assertEqual("first lesson", self.run_pipeline(self.RUN, self.REVIEW))

    def test_fix_round_lesson_replaces_the_first(self):
        failed = {**self.REVIEW, "verdict": "FAIL"}
        self.assertEqual("later lesson", self.run_pipeline(self.RUN, failed, {**self.REVIEW, "learned": "later lesson"}))

    def test_fix_round_without_lesson_keeps_the_first(self):
        failed = {**self.REVIEW, "verdict": "FAIL"}
        self.assertEqual("first lesson", self.run_pipeline(self.RUN, failed, {**self.REVIEW, "learned": None}))

    def test_failed_run_keeps_its_lesson(self):
        crashed = {**self.RUN, "returncode": 1, "response": "gave up\nLearned: the build needs node 20"}
        self.assertEqual("the build needs node 20", self.run_pipeline(crashed, self.REVIEW))

    def test_every_prompt_asks_for_the_line(self):
        cfg = route.load_config()
        for key in ("prompt", "fixPrompt", "bugFixPrompt", "containerPrompt", "containerFixPrompt",
                    "containerBugFixPrompt"):
            self.assertTrue(pipeline.pipeline_prompt(cfg, key, plan="p", report="r").endswith(pipeline.LEARNED_ASK))

    def test_learned_note_becomes_the_record_summary(self):
        info = {"planned_size": "M", "work": "feature", "model": "m", "tags": ["x"]}
        with mock.patch.object(pipeline, "learn", return_value="ok") as learn:
            pipeline.record_learning(Path("."), info, "success", "w", "none", "route M", "tests need X")
        argv = learn.call_args.args
        self.assertEqual("tests need X", argv[argv.index("--summary") + 1])
        self.assertIn("route M", argv[argv.index("--approach") + 1])


class LeanSessionTests(unittest.TestCase):
    def test_review_session_has_only_read_tools_and_no_mcp_or_skills(self):
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps({"result": "ok", "usage": {}}), stderr="")
        with mock.patch.object(review, "executable", return_value="claude"), \
                mock.patch.object(review, "claude_env", return_value={}), \
                mock.patch.object(review.subprocess, "run", return_value=done) as run:
            review.run_claude("p", Path("."), "sonnet")
        argv = run.call_args.args[0]
        self.assertEqual("Read,Grep,Glob", argv[argv.index("--tools") + 1])
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--disable-slash-commands", argv)

    def test_needs_mcp_keeps_mcp_and_skills_for_the_implementer(self):
        cfg = route.load_config()
        argv = pipeline.with_mcp(cfg)["headless"]["claude"]
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertNotIn("--disable-slash-commands", argv)
        self.assertIn("--strict-mcp-config", cfg["headless"]["claude"])

    def test_needs_line_is_parsed(self):
        effort = "# t\n\n## Effort\n- Size: S\n- Needs: `MCP`, skills\n"
        self.assertEqual(["mcp", "skills"], route.plan_info(effort)["needs"])
        self.assertEqual(["no mcp"], route.plan_info("# t\n\n## Effort\n- Needs: no mcp\n")["needs"])
        self.assertEqual([], route.plan_info("# t\n\n## Effort\n- Size: S\n")["needs"])

    def run_pipeline_with_needs(self, needs_line):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = root / "main" / ".plans" / "t.md"
            plan.parent.mkdir(parents=True)
            plan.write_text("# t\n\n## Effort\n- Size: M\n" + needs_line + "\n## Routing\n- Routed size: M\n"
                            "- CLI: claude\n- Model: claude-sonnet-5-5\n", encoding="utf-8")
            (root / "main-t").mkdir()
            base = ContainerTests.CONTAINER_CFG
            cfg = {**base, "headless": {**base["headless"], "claude": [
                "claude", "-p", "--strict-mcp-config", "--disable-slash-commands", "{prompt}"]}}

            def fake_git(args, cwd):
                if args[:2] == ["rev-parse", "--show-toplevel"]:
                    return str(root / "main")
                return "1" if args[:2] == ["rev-list", "--count"] else ""

            ok = {"timeout": False, "returncode": 0, "stderr": "", "response": "done", "data": {}, "seconds": 5,
                  "tokens": 100}
            stop = {"verdict": "BASELINE_FAIL", "bugs": 0, "files": 1, "lines": 5, "reviewer": "build",
                    "first_confirmed": "x"}
            seen = []
            args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
            routed = {"size": "M", "target": {"cli": "claude", "model": "claude-sonnet-5-5"}, "reasons": ["ok"]}
            with mock.patch.object(pipeline, "git", side_effect=fake_git), \
                    mock.patch.object(pipeline, "doctor", return_value=([], [])), \
                    mock.patch.object(pipeline, "route_plan", return_value=routed), \
                    mock.patch.object(pipeline, "ensure_plans_excluded"), \
                    mock.patch.object(pipeline, "add_recalled_learnings"), \
                    mock.patch.object(pipeline, "add_memory_decisions"), \
                    mock.patch.object(pipeline.tips, "append_to_plan"), \
                    mock.patch.object(pipeline, "implementer_argv",
                                      side_effect=lambda c, t, p: seen.append(c["headless"]["claude"]) or ["claude"]), \
                    mock.patch.object(pipeline, "run_implementer", return_value=ok), \
                    mock.patch.object(pipeline, "run_review", return_value=stop), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                pipeline.run(args, cfg)
        return seen[0], out.getvalue()

    def test_pipeline_with_needs_mcp_runs_the_implementer_with_mcp(self):
        argv, out = self.run_pipeline_with_needs("- Needs: mcp\n")
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertIn("plan needs MCP", out)

    def test_pipeline_warns_on_unknown_needs_and_stays_lean(self):
        argv, out = self.run_pipeline_with_needs("- Needs: no mcp\n")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("unknown '- Needs:' value(s) ignored: no mcp", out)

    def test_claude_implementer_loads_no_mcp_or_skills(self):
        argv = route.load_config()["headless"]["claude"]
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertNotIn("--tools", argv)


class ReviewQualityTests(unittest.TestCase):
    def test_planned_paths_reads_bold_bullets_under_files_heading(self):
        plan = "# t\n\n## Files\n- **Create `a/b.py`**\n- **Modify `c.md`**: note\n\n## Steps\n- x.py\n"
        self.assertEqual({"a/b.py", "c.md"}, review.planned_paths(plan))

    def test_planned_paths_plain_bullets_and_files_bullet_form(self):
        self.assertEqual({"a/b.py", "c.md"}, review.planned_paths("## Files\n- a/b.py\n- c.md\n\n## Steps\n"))
        bullet = "- **Files**\n  - a/b.py\n  - c.md\n- **Steps**\n  - other.py\n"
        self.assertEqual({"a/b.py", "c.md"}, review.planned_paths(bullet))

    def test_planned_paths_none_for_empty_block(self):
        self.assertIsNone(review.planned_paths("## Files\nnothing here\n\n## Steps\n- x.py\n"))

    def test_serious_count(self):
        confirmed = "- **High** a.py:1 bad\n- **Medium** b.py:2 bad\n- **Low** c.py:3 nit\n"
        self.assertEqual(2, review.serious_count(confirmed))
        self.assertEqual(0, review.serious_count("None."))
        self.assertEqual(0, review.serious_count("- a.py:1 bad, no severity"))
        self.assertNotIn("high- or medium-severity", review.VERIFY_PROMPT)
        self.assertIn("no confirmed high-severity finding", review.VERIFY_PROMPT)

    def test_score_false_never_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "t.md"
            plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- CLI: claude\n- Model: m\n", encoding="utf-8")
            for verdict in ("PASS", "FAIL"):
                verified = f"## Checklist\nok\n## Confirmed\nNone.\n\nVERDICT: {verdict}; BUGS: 0"
                with mock.patch.object(review, "git", return_value="x"), \
                        mock.patch.object(review, "load_config", return_value={"reviewers": {"claude": {"model": "m"}}}), \
                        mock.patch.object(review, "diff_size", return_value=(1, 1)), \
                        mock.patch.object(review, "first_pass", return_value=("r", "claude", 10)), \
                        mock.patch.object(review, "run_claude", return_value=(verified, 5)), \
                        mock.patch.object(review, "record_score") as record, \
                        contextlib.redirect_stdout(io.StringIO()):
                    result = review.run_review(plan, "master", 3, score=False)
                record.assert_not_called()
                self.assertEqual(verdict, result["verdict"])

    def test_score_false_never_records_on_gate_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "t.md"
            plan.write_text("# t\n\n## Effort\n- Size: M\n- Build: b\n- Test: t\n\n## Routing\n- CLI: claude\n- Model: m\n",
                            encoding="utf-8")
            with mock.patch.object(review, "git", return_value="x"), \
                    mock.patch.object(review, "load_config", return_value={"gates": {"testTimeoutSeconds": 10}}), \
                    mock.patch.object(review, "original_plan_info", return_value=None), \
                    mock.patch.object(review, "diff_size", return_value=(1, 1)), \
                    mock.patch.object(review, "baseline_passes", return_value=(True, "")), \
                    mock.patch.object(review, "record_score") as record, \
                    contextlib.redirect_stdout(io.StringIO()):
                with mock.patch.object(review, "run_build", return_value=(False, "err")):
                    res = review.run_review(plan, "master", 3, score=False)
                self.assertEqual("BUILD_FAIL", res["verdict"])
                with mock.patch.object(review, "run_build", side_effect=[(True, "ok"), (False, "err")]), \
                        mock.patch.object(review.repo_commands, "remember"):
                    res = review.run_review(plan, "master", 3, score=False)
                self.assertEqual("TEST_FAIL", res["verdict"])
            record.assert_not_called()

    def test_clean_first_pass_skips_verifier(self):
        clean = "## Checklist\n1. MET — ok\n\n## Findings\nNo issues found.\n"
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "t.md"
            plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- CLI: claude\n- Model: m\n", encoding="utf-8")
            with mock.patch.object(review, "git", return_value="x"), \
                    mock.patch.object(review, "load_config", return_value={"reviewers": {"claude": {"model": "opus"}}}), \
                    mock.patch.object(review, "diff_size", return_value=(1, 1)), \
                    mock.patch.object(review, "first_pass", return_value=(clean, "agy / m", None)), \
                    mock.patch.object(review, "run_claude") as verifier, \
                    mock.patch.object(review, "record_score", return_value="scored") as record, \
                    contextlib.redirect_stdout(io.StringIO()):
                result = review.run_review(plan, "master", 0)
            verifier.assert_not_called()
            record.assert_called_once()
            self.assertEqual("PASS", result["verdict"])
            self.assertEqual(0, result["bugs"])
            self.assertIn("Verifier: skipped (clean first pass)", plan.with_name("t.review.md").read_text(encoding="utf-8"))

    def test_findings_or_not_met_still_runs_verifier(self):
        self.assertFalse(review.clean_first_pass("## Checklist\n1. NOT MET — missing\n\n## Findings\nNo issues found.\n"))
        self.assertFalse(review.clean_first_pass("## Checklist\n1. MET\n\n## Findings\n1. High a.py:1 bug\n"))
        self.assertFalse(review.clean_first_pass("## Findings\nNo issues found.\n"))
        self.assertTrue(review.clean_first_pass("## Checklist\n1. MET\n\n## Findings\nNo issues found.\n"))


class BugFixRoundTests(unittest.TestCase):
    TARGET = {"cli": "claude", "model": "m"}
    CFG = {**route.load_config(), "routes": {"M": [TARGET]}}

    def run_pipeline(self, reviews, fixes):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = root / "repo" / ".plans" / "t.md"
            plan.parent.mkdir(parents=True)
            plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- Routed size: M\n- CLI: claude\n- Model: m\n",
                            encoding="utf-8")
            (root / "repo-t").mkdir()

            def fake_git(args, cwd):
                return str(root / "repo") if args[:2] == ["rev-parse", "--show-toplevel"] else "1" if args[0] == "rev-list" else ""

            ok = {"timeout": False, "returncode": 0, "stderr": "", "response": "", "data": {}, "seconds": 1, "tokens": 1}
            args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
            routed = {"size": "M", "target": self.TARGET, "reasons": ["ok"]}
            with mock.patch.object(pipeline, "git", side_effect=fake_git), \
                    mock.patch.object(pipeline, "doctor", return_value=([], [])), \
                    mock.patch.object(pipeline, "route_plan", return_value=routed), \
                    mock.patch.object(pipeline, "ensure_plans_excluded"), \
                    mock.patch.object(pipeline, "add_recalled_learnings"), \
                    mock.patch.object(pipeline, "add_memory_decisions"), \
                    mock.patch.object(pipeline.tips, "append_to_plan"), \
                    mock.patch.object(pipeline, "implementer_argv", return_value=["claude"]), \
                    mock.patch.object(pipeline, "run_implementer", return_value=ok), \
                    mock.patch.object(pipeline, "run_review", side_effect=reviews), \
                    mock.patch.object(pipeline, "fix_round", side_effect=fixes) as fix, \
                    mock.patch.object(pipeline, "record_learning"), \
                    contextlib.redirect_stdout(io.StringIO()):
                result = pipeline.run(args, self.CFG)
            return result, fix

    @staticmethod
    def rev(verdict="PASS", serious=0):
        return {"verdict": verdict, "bugs": serious, "files": 1, "lines": 1, "reviewer": "claude",
                "serious_bugs": serious, "first_confirmed": ""}

    def test_one_bug_fix_round_by_original_target(self):
        (verdict, summary), fix = self.run_pipeline([self.rev(serious=2)], [self.rev(serious=0)])
        self.assertEqual("PASS", verdict)
        self.assertIn("bug-fix round", summary)
        fix.assert_called_once()
        self.assertIs(self.TARGET, fix.call_args.args[3])
        self.assertEqual("bugs", fix.call_args.kwargs["kind"])

    def test_no_bug_fix_round_without_serious_bugs_and_never_a_second(self):
        (_, summary), fix = self.run_pipeline([self.rev(serious=0)], [])
        fix.assert_not_called()
        self.assertNotIn("bug-fix", summary)
        _, fix = self.run_pipeline([self.rev(serious=1)], [self.rev(serious=1)])
        fix.assert_called_once()


class BaselineTests(unittest.TestCase):
    FAILING = 'python -c "import sys; sys.exit(1)"'
    BAD_FILE = 'python -c "import os, sys; sys.exit(1 if os.path.exists(\'bad.txt\') else 0)"'
    CFG = {"gates": {"testTimeoutSeconds": 60}}

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        (self.repo / "a.txt").write_text("a", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        self.git("checkout", "-q", "-b", "change")
        (self.repo / "bad.txt").write_text("b", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "change")
        self.plan = self.root / "task.md"
        self.plan.write_text("# t", encoding="utf-8")
        patcher = mock.patch.object(route, "DATA", self.root / "data")
        patcher.start()
        self.addCleanup(patcher.stop)

    def build_gate(self, command, round_number=review.MAX_FIX_ROUNDS):
        info = {"build": command, "model": "m"}
        with mock.patch.object(review, "record_score", return_value="scored") as score, \
                mock.patch.object(review.repo_commands, "remember"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = review.build_gate(self.plan, info, self.repo, "master", round_number, self.CFG, "repo")
        return result, score

    def worktrees(self):
        out = subprocess.run(["git", "worktree", "list"], cwd=self.repo, capture_output=True, text=True).stdout
        return out.strip().splitlines()

    def test_change_and_base_fail_is_baseline_fail_unscored_with_both_outputs(self):
        result, score = self.build_gate(self.FAILING)
        self.assertEqual("BASELINE_FAIL", result["verdict"])
        self.assertEqual("build", result["reviewer"])
        score.assert_not_called()
        report = self.plan.with_name("task.review.md").read_text(encoding="utf-8")
        self.assertIn("Already failing on the base commit", report)
        self.assertIn("Base output:", report)
        self.assertIn("Output with the change:", report)

    def test_base_passes_change_fails_is_build_fail(self):
        result, score = self.build_gate(self.BAD_FILE, 0)
        self.assertEqual("BUILD_FAIL", result["verdict"])
        score.assert_not_called()

    def test_second_check_uses_cache_and_runs_nothing_on_base(self):
        real = review.run_build
        with mock.patch.object(review, "run_build", side_effect=real) as run_build:
            first = review.baseline_passes(self.BAD_FILE, self.repo, "master", 60)
            second = review.baseline_passes(self.BAD_FILE, self.repo, "master", 60)
        self.assertIs(first[0], True)
        self.assertIs(second[0], True)
        self.assertEqual(1, run_build.call_count)
        self.assertTrue((route.DATA / "baseline.json").is_file())

    def test_base_failure_is_never_cached(self):
        real = review.run_build
        with mock.patch.object(review, "run_build", side_effect=real) as run_build:
            first = review.baseline_passes(self.FAILING, self.repo, "master", 60)
            second = review.baseline_passes(self.FAILING, self.repo, "master", 60)
        self.assertIs(first[0], False)
        self.assertIs(second[0], False)
        self.assertEqual(2, run_build.call_count)
        self.assertFalse((route.DATA / "baseline.json").exists())

    def test_dependency_folder_inside_another_ignored_folder_is_found(self):
        (self.repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "build" / "web" / "node_modules").mkdir(parents=True)
        (self.repo / "build" / "web" / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        self.assertEqual(["build/web/node_modules/"], review.local_setup(self.repo))

    def test_non_ascii_dependency_path_is_found(self):
        (self.repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "café" / "node_modules").mkdir(parents=True)
        (self.repo / "café" / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        self.assertEqual(["café/node_modules/"], review.local_setup(self.repo))

    def test_search_stops_at_depth_limit_and_skips_git(self):
        (self.repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        deep = self.repo / "build" / "a" / "b" / "c" / "d" / "node_modules"
        deep.mkdir(parents=True)
        (deep / "x.js").write_text("x", encoding="utf-8")
        (self.repo / "build" / ".git" / "node_modules").mkdir(parents=True)
        self.assertEqual([], review.local_setup(self.repo))

    def test_ignored_env_file_counts_as_local_setup(self):
        (self.repo / ".gitignore").write_text(".env\n.env.*\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "api").mkdir()
        (self.repo / "api" / ".env.local").write_text("K=v", encoding="utf-8")
        self.assertEqual(["api/.env.local"], review.local_setup(self.repo))

    def test_base_failing_differently_keeps_the_fix_round(self):
        command = 'python -c "import os, sys; print(\'new\' if os.path.exists(\'bad.txt\') else \'old\'); sys.exit(1)"'
        result, score = self.build_gate(command, 0)
        self.assertEqual("BUILD_FAIL", result["verdict"])

    def test_dotnet_failure_in_two_checkouts_compares_equal(self):
        def build(root, elapsed):
            return (f"{root}\\src\\Api\\Program.cs(12,5): error CS1002: ; expected [{root}\\src\\Api\\Api.csproj]\n"
                    f"Build FAILED.\n    1 Error(s)\nTime Elapsed {elapsed}\n  Total time: 1.2345 Seconds\n")
        change_root = self.root / "work" / "repo"
        base_root = self.root / "data" / "baseline" / "tmpab12"
        change = review.comparable(build(change_root.as_posix().replace("/", "\\"), "00:00:03.27"), change_root)
        base = review.comparable(build(base_root.as_posix().replace("/", "\\").lower(), "00:00:05.91"), base_root)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(review.same_failure(change, base, "build"))

    def test_root_is_masked_as_given_and_resolved(self):
        given = self.root / "links" / "work"
        real = self.root / "real" / "work"
        given_bs = given.as_posix().replace("/", "\\")
        with mock.patch.object(Path, "resolve", return_value=real):
            out = review.comparable(f"{given_bs}\\a.cs(1): error\n{real.as_posix()}/b.cs(2): error", given)
        self.assertEqual("<root>/a.cs(1): error\n<root>/b.cs(2): error", out)

    def test_cut_short_first_line_is_dropped(self):
        output = "x" * (review.BUILD_OUTPUT_CHARS - 6) + "\nerror"
        self.assertEqual("error", review.comparable(output, self.repo))

    def test_same_failure_ignores_durations(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(review.same_failure("Ran 3 tests in 1.20s\nFAILED", "Ran 3 tests in 0.98s\nFAILED", "tests"))
            self.assertFalse(review.same_failure("FAILED (failures=2)", "FAILED (failures=1)", "tests"))

    def test_failed_cache_write_warns_and_keeps_the_answer(self):
        with mock.patch.object(review.os, "replace", side_effect=PermissionError("in use")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            passed, _ = review.baseline_passes(self.BAD_FILE, self.repo, "master", 60)
        self.assertIs(passed, True)
        self.assertIn("baseline answer not cached", err.getvalue())
        self.assertEqual([], [p.name for p in route.DATA.glob(".baseline-*")])

    def test_base_failure_is_unknown_when_checkout_has_dependency_folders(self):
        (self.repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        (self.repo / "web" / "node_modules").mkdir(parents=True)
        (self.repo / "web" / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            passed, _ = review.baseline_passes(self.FAILING, self.repo, "master", 60)
        self.assertIsNone(passed)
        self.assertIn("web/node_modules/", err.getvalue())
        result, score = self.build_gate(self.FAILING, 0)
        self.assertEqual("BUILD_FAIL", result["verdict"])

    def test_unknown_when_no_merge_base_and_not_cached(self):
        with contextlib.redirect_stderr(io.StringIO()):
            passed, _ = review.baseline_passes(self.FAILING, self.repo, "no-such-branch", 60)
        self.assertIsNone(passed)
        self.assertFalse((route.DATA / "baseline.json").exists())

    def test_timeout_on_base_is_unknown_and_not_cached(self):
        with mock.patch.object(review, "run_build", return_value=(False, "`x` timed out after 7s")), \
                contextlib.redirect_stderr(io.StringIO()):
            passed, _ = review.baseline_passes("x", self.repo, "master", 7)
        self.assertIsNone(passed)
        self.assertFalse((route.DATA / "baseline.json").exists())

    def test_no_temp_worktree_is_left_behind(self):
        review.baseline_passes(self.FAILING, self.repo, "master", 60)
        self.assertEqual(1, len(self.worktrees()))
        self.assertEqual([], list((route.DATA / "baseline").iterdir()))

    def test_pipeline_baseline_fail_runs_no_fix_round_and_no_learning(self):
        cfg = ContainerTests.CONTAINER_CFG
        plan = self.root / "main" / ".plans" / "t.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# t\n\n## Effort\n- Size: M\n\n## Routing\n- Routed size: M\n- CLI: claude\n"
                        "- Model: claude-sonnet-5-5\n", encoding="utf-8")
        (self.root / "main-t").mkdir()
        ok_claude = {"timeout": False, "returncode": 0, "stderr": "", "response": "done",
                     "data": {}, "seconds": 5, "tokens": 100}

        def fake_git(args, cwd):
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return str(self.root / "main")
            if args[:2] == ["rev-list", "--count"]:
                return "1"
            return ""

        args = mock.Mock(plan=str(plan), base="master", dry_run=False, target=None)
        routed = {"size": "M", "target": cfg["routes"]["M"][1], "reasons": ["ok"]}
        baseline = {"verdict": "BASELINE_FAIL", "bugs": 0, "files": 1, "lines": 5, "reviewer": "build",
                    "first_confirmed": "build already fails on base: b"}
        with mock.patch.object(pipeline, "git", side_effect=fake_git), \
                mock.patch.object(pipeline, "doctor", return_value=([], [])), \
                mock.patch.object(pipeline, "route_plan", return_value=routed), \
                mock.patch.object(pipeline, "ensure_plans_excluded"), \
                mock.patch.object(pipeline, "add_recalled_learnings"), \
                mock.patch.object(pipeline, "add_memory_decisions"), \
                mock.patch.object(pipeline.tips, "append_to_plan"), \
                mock.patch.object(pipeline, "implementer_argv", return_value=["claude", "-p"]), \
                mock.patch.object(pipeline, "run_implementer", return_value=ok_claude), \
                mock.patch.object(pipeline, "record_score"), \
                mock.patch.object(pipeline, "run_review", return_value=baseline), \
                mock.patch.object(pipeline, "fix_round") as fix_round, \
                mock.patch.object(pipeline, "record_learning") as learning, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            verdict, summary = pipeline.run(args, cfg)
        self.assertEqual("BASELINE_FAIL", verdict)
        self.assertIn("already fails build", summary)
        self.assertIn("pipeline done: BASELINE_FAIL", out.getvalue())
        fix_round.assert_not_called()
        learning.assert_not_called()


class DialAndSavingsTests(unittest.TestCase):
    DIAL_CFG = {
        **CFG,
        "dial": {
            "mode": "balanced",
            "presets": {"quality": 0.0, "balanced": 0.25, "save": 0.5},
            "quotaWeight": 0.2,
            "defaultCostByCli": {"agy": 0.2, "claude": 0.8},
        },
        "routes": {
            "S": [
                {"cli": "agy", "model": "gemini", "pool": "Gemini", "cost": 0.15},
                {"cli": "claude", "model": "sonnet", "cost": 0.75},
            ],
            "M": [
                {"cli": "agy", "model": "gemini", "pool": "Gemini", "cost": 0.15},
                {"cli": "claude", "model": "sonnet", "cost": 0.75},
            ],
            "L": [
                {"cli": "agy", "model": "sonnet-high", "pool": "Claude", "cost": 0.5},
                {"cli": "claude", "model": "sonnet", "cost": 0.75},
            ],
            "XL": [
                {"cli": "agy", "model": "opus-high", "pool": "Claude", "cost": 0.8},
                {"cli": "claude", "model": "opus", "cost": 1.0},
            ],
        },
        "candidates": {"S": [], "M": [], "L": [], "XL": []},
    }

    def setUp(self):
        patcher_learner = mock.patch.object(learner, "date", FixedDate)
        patcher_route = mock.patch.object(route, "date", FixedDate)
        patcher_learner.start()
        patcher_route.start()
        self.addCleanup(patcher_learner.stop)
        self.addCleanup(patcher_route.stop)

    def test_resolve_dial_presets_floats_missing_config_and_invalid(self):
        # Missing "dial" key defaults to ("quality", 0.0)
        self.assertEqual(("quality", 0.0), route.resolve_dial(CFG))
        # Config default mode ("balanced" -> 0.25)
        self.assertEqual(("balanced", 0.25), route.resolve_dial(self.DIAL_CFG))
        # Case-insensitive preset overrides
        self.assertEqual(("quality", 0.0), route.resolve_dial(self.DIAL_CFG, "QUALITY"))
        self.assertEqual(("balanced", 0.25), route.resolve_dial(self.DIAL_CFG, "Balanced"))
        self.assertEqual(("save", 0.5), route.resolve_dial(self.DIAL_CFG, "save"))
        # Numeric float strings and floats in [0.0, 1.0]
        self.assertEqual(("0.00", 0.0), route.resolve_dial(self.DIAL_CFG, "0"))
        self.assertEqual(("0.40", 0.4), route.resolve_dial(self.DIAL_CFG, "0.4"))
        self.assertEqual(("1.00", 1.0), route.resolve_dial(self.DIAL_CFG, 1.0))
        # Reject invalid values cleanly
        for bad in ("turbo", "-0.1", "1.01", "nan", "inf", "-inf", "", True):
            with self.assertRaises(SystemExit):
                route.resolve_dial(self.DIAL_CFG, bad)

    def test_target_cost_explicit_fallback_quota_penalty_and_missing_pools(self):
        gem = {"cli": "agy", "model": "gemini", "pool": "Gemini", "cost": 0.15}
        son = {"cli": "claude", "model": "sonnet"}  # no explicit cost, no pool -> defaultCostByCli["claude"] = 0.8
        other = {"cli": "other", "model": "x"}  # unknown cli -> 0.5

        # Full quota (100% left) -> 0 penalty
        self.assertAlmostEqual(0.15, route.target_cost(gem, {"Gemini": 100.0}, self.DIAL_CFG))
        # Low remaining quota: 30% left -> (100 - 30)/100 * 0.2 = 0.14 penalty -> 0.29
        self.assertAlmostEqual(0.29, route.target_cost(gem, {"Gemini": 30.0}, self.DIAL_CFG))
        # 90% left -> (100 - 90)/100 * 0.2 = 0.02 penalty -> 0.17 (less than 30% left)
        self.assertAlmostEqual(0.17, route.target_cost(gem, {"Gemini": 90.0}, self.DIAL_CFG))
        # Missing or empty pools (quota check failed) -> base cost only, no crash
        self.assertAlmostEqual(0.15, route.target_cost(gem, None, self.DIAL_CFG))
        self.assertAlmostEqual(0.15, route.target_cost(gem, {}, self.DIAL_CFG))
        # Fallbacks and clamping
        self.assertAlmostEqual(0.8, route.target_cost(son, {"Gemini": 50.0}, self.DIAL_CFG))
        self.assertAlmostEqual(0.5, route.target_cost(other, None, self.DIAL_CFG))
        high_base = {"cli": "agy", "model": "expensive", "pool": "Gemini", "cost": 0.95}
        self.assertAlmostEqual(1.0, route.target_cost(high_base, {"Gemini": 10.0}, self.DIAL_CFG))

    def test_learned_mode_weighs_cost_and_keeps_escalation_quality_only(self):
        learned_cfg = {
            **self.DIAL_CFG,
            "learner": {"enabled": True, "alpha": 0.35, "ridge": 1.0, "prior": 0.75, "minScores": 0},
        }
        info = {"work": "feature", "tags": ["dotnet"], "files": 4.0}
        # gemini (cost 0.15) scores 0.80, sonnet (cost 0.75) scores 0.88 (same sample count -> equal std)
        records = (
            [{"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
              "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.80}] * 6
            + [{"date": TODAY, "model": "sonnet", "size": "M", "work": "feature",
                "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.88}] * 6
        )

        # Under quality (0.0), higher-scoring sonnet wins
        reasons_q, kinds_q = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0}), \
                mock.patch.object(route, "load_scores", return_value=records):
            sz_q, tgt_q = route.select_target(learned_cfg, info, 1, reasons_q, kinds_q, repo="app", dial="quality")
        self.assertEqual(("M", "sonnet"), (sz_q, tgt_q["model"]))
        self.assertFalse(any("dial " in r for r in reasons_q))

        # Under balanced (0.25) and save (0.50), cheaper gemini beats sonnet (0.60 cost gap * 0.25 = 0.15 > ~0.08 gap)
        for mode in ("balanced", "save"):
            reasons_m, kinds_m = [], []
            with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0}), \
                    mock.patch.object(route, "load_scores", return_value=records):
                sz_m, tgt_m = route.select_target(learned_cfg, info, 1, reasons_m, kinds_m, repo="app", dial=mode)
            self.assertEqual(("M", "gemini"), (sz_m, tgt_m["model"]))
            self.assertNotIn("exploring", kinds_m)
            self.assertTrue(any(f"dial {mode}" in r and "util=" in r for r in reasons_m))

        # Quality escalation independence (1): all M models < escalateBelow (0.6) -> still escalates under save (1.0)
        weak_m = (
            [{"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
              "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.25}] * 5
            + [{"date": TODAY, "model": "sonnet", "size": "M", "work": "feature",
                "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.30}] * 5
        )
        reasons_esc, kinds_esc = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0, "Claude": 100.0}), \
                mock.patch.object(route, "load_scores", return_value=weak_m):
            sz_esc, _ = route.select_target(learned_cfg, info, 1, reasons_esc, kinds_esc, repo="app", dial="1.0")
        self.assertEqual("L", sz_esc)
        self.assertIn("escalated", kinds_esc)

        # Quality escalation independence (2): high-cost model has raw mean >= 0.6 (~0.75), even though
        # mean - 1.0 * 0.75 = 0.0 < 0.6 -> must NOT trigger spurious escalation
        solid_expensive = (
            [{"date": TODAY, "model": "gemini", "size": "M", "work": "feature",
              "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.30}] * 5
            + [{"date": TODAY, "model": "sonnet", "size": "M", "work": "feature",
                "tags": ["dotnet"], "files_changed": 4, "repo": "app", "score": 0.78}] * 5
        )
        reasons_no_esc, kinds_no_esc = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0, "Claude": 100.0}), \
                mock.patch.object(route, "load_scores", return_value=solid_expensive):
            sz_no_esc, _ = route.select_target(learned_cfg, info, 1, reasons_no_esc, kinds_no_esc, repo="app", dial="1.0")
        self.assertEqual("M", sz_no_esc)
        self.assertNotIn("escalated", kinds_no_esc)

    def test_legacy_mode_pick_best_weighs_cost_unscored_and_raw_avg_escalation(self):
        legacy_cfg = {**self.DIAL_CFG, "learner": {"enabled": False}}
        # gemini (cost 0.15) avg 0.80 vs sonnet (cost 0.75) avg 0.88
        records = [score("gemini", 0.80)] * 3 + [score("sonnet", 0.88)] * 3

        reasons_q, kinds_q = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0}), \
                mock.patch.object(route, "load_scores", return_value=records):
            sz_q, tgt_q = route.select_target(legacy_cfg, INFO, 1, reasons_q, kinds_q, dial="quality")
        self.assertEqual(("M", "sonnet"), (sz_q, tgt_q["model"]))

        reasons_b, kinds_b = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0}), \
                mock.patch.object(route, "load_scores", return_value=records):
            sz_b, tgt_b = route.select_target(legacy_cfg, INFO, 1, reasons_b, kinds_b, dial="balanced")
        self.assertEqual(("M", "gemini"), (sz_b, tgt_b["model"]))
        self.assertTrue(any("best score 0.80" in r for r in reasons_b))
        self.assertTrue(any("dial balanced" in r for r in reasons_b))

        # Unscored targets: cost_weight > 0 picks lowest-cost target; cost_weight == 0 picks first in config order
        rev_targets = [
            {"cli": "claude", "model": "sonnet", "cost": 0.75},
            {"cli": "agy", "model": "gemini", "cost": 0.15},
        ]
        t0, avg0, _, _ = route.pick_best(rev_targets, [], "M", INFO, legacy_cfg, costs=[0.75, 0.15], cost_weight=0.0)
        self.assertEqual("sonnet", t0["model"])
        self.assertIsNone(avg0)
        t1, avg1, _, _ = route.pick_best(rev_targets, [], "M", INFO, legacy_cfg, costs=[0.75, 0.15], cost_weight=0.25)
        self.assertEqual("gemini", t1["model"])
        self.assertIsNone(avg1)

        # Raw avg preserved for escalation: expensive model with avg 0.70 (>= 0.6) does NOT escalate even at w=1.0
        ok_exp = [score("gemini", 0.65)] * 3 + [score("sonnet", 0.70)] * 3
        reasons_ne, kinds_ne = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0, "Claude": 100.0}), \
                mock.patch.object(route, "load_scores", return_value=ok_exp):
            sz_ne, _ = route.select_target(legacy_cfg, INFO, 1, reasons_ne, kinds_ne, dial="1.0")
        self.assertEqual("M", sz_ne)
        self.assertNotIn("escalated", kinds_ne)

        # Sub-threshold cheap model (0.55, util 0.5125) must not out-utility a passing model (0.68, util 0.4925)
        # and cause spurious escalation from M to L
        mixed = [score("gemini", 0.55)] * 3 + [score("sonnet", 0.68)] * 3
        reasons_mx, kinds_mx = [], []
        with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 100.0, "Claude": 100.0}), \
                mock.patch.object(route, "load_scores", return_value=mixed):
            sz_mx, tgt_mx = route.select_target(legacy_cfg, INFO, 1, reasons_mx, kinds_mx, dial="balanced")
        self.assertEqual(("M", "sonnet"), (sz_mx, tgt_mx["model"]))
        self.assertNotIn("escalated", kinds_mx)

    def test_cmd_dial_persists_mode_and_pipeline_forwards_dial(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cfg_path = data_dir / "routing.json"
            with mock.patch.object(route, "DATA", data_dir), \
                    mock.patch.object(route, "CONFIG", cfg_path):
                # Reading current dial without user routing.json
                cfg = json.loads(route.DEFAULT_CONFIG.read_text(encoding="utf-8"))
                out_read = io.StringIO()
                with contextlib.redirect_stdout(out_read):
                    route.cmd_dial(mock.Mock(value=None), cfg)
                self.assertIn("dial: balanced (weight 0.25)", out_read.getvalue())
                self.assertIn("presets:", out_read.getvalue())

                # Setting dial when routing.json does not exist yet creates it from DEFAULT_CONFIG
                out_set = io.StringIO()
                with contextlib.redirect_stdout(out_set):
                    route.cmd_dial(mock.Mock(value="save"), cfg)
                self.assertTrue(cfg_path.is_file())
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual("save", saved["dial"]["mode"])
                self.assertIn("routes", saved)

                # Preserve custom user overrides on subsequent dial updates
                saved["notify"] = {"enabled": False}
                cfg_path.write_text(json.dumps(saved), encoding="utf-8")
                loaded = route.load_config()
                self.assertEqual(("save", 0.5), route.resolve_dial(loaded))

                with contextlib.redirect_stdout(io.StringIO()):
                    route.cmd_dial(mock.Mock(value="0.4"), loaded)
                saved2 = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertAlmostEqual(0.4, saved2["dial"]["mode"])
                self.assertEqual({"enabled": False}, saved2["notify"])

            # pipeline.py --dial forwards dial override to route_plan
            repo = Path(tmp) / "repo"
            (repo / ".plans").mkdir(parents=True)
            plan = repo / ".plans" / "dial-task.md"
            plan.write_text("## Effort\n- Size: M\n- Risk: low\n- Work: feature\n", encoding="utf-8")
            route_calls = []

            def fake_route_plan(p, c, escalate=False, forced=None, dial=None):
                route_calls.append(dial)
                return {"size": "M", "target": {"cli": "agy", "model": "gemini"}, "reasons": ["dial save"]}

            def fake_git(args, cwd=None):
                if args[:2] == ["rev-parse", "--show-toplevel"]:
                    return str(repo)
                if args[:2] == ["worktree", "add"]:
                    Path(args[2]).mkdir(parents=True, exist_ok=True)
                return ""

            argv = ["pipeline.py", str(plan), "--base", "master", "--dry-run", "--dial", "save"]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(pipeline, "load_config", return_value=FIX_CFG), \
                    mock.patch.object(pipeline, "doctor", return_value=([], [])), \
                    mock.patch.object(pipeline, "route_plan", side_effect=fake_route_plan), \
                    mock.patch.object(pipeline, "ensure_plans_excluded"), \
                    mock.patch.object(pipeline, "git", side_effect=fake_git), \
                    mock.patch.object(pipeline, "add_recalled_learnings"), \
                    mock.patch.object(pipeline, "add_memory_decisions"), \
                    mock.patch.object(pipeline.tips, "append_to_plan"), \
                    mock.patch.object(pipeline, "implementer_argv", return_value=["agy", "go"]), \
                    mock.patch("sys.stdout", mock.MagicMock()):
                pipeline.main()
            self.assertEqual(["save"], route_calls)

            # route.py main() --dial and dial subcommand CLI wiring
            route_plan_calls = []

            def fake_cmd_route_plan(p, c, escalate, forced, dial=None):
                route_plan_calls.append(dial)
                return {"size": "M", "target": {"cli": "agy", "model": "gemini"}, "reasons": ["ok"], "command": "agy"}

            with mock.patch.object(sys, "argv", ["route.py", "route", str(plan), "--dial", "balanced"]), \
                    mock.patch.object(route, "load_config", return_value=self.DIAL_CFG), \
                    mock.patch.object(route, "route_plan", side_effect=fake_cmd_route_plan), \
                    mock.patch("sys.stdout", mock.MagicMock()):
                route.main()
            self.assertEqual(["balanced"], route_plan_calls)

    def test_claude_tokens_saved_estimation_and_stats_dashboard_rendering(self):
        # Legacy claude record without "cli", agy hosted claude model (offloaded!), failed offloaded task,
        # size M with Claude avg, size S without Claude avg (falls back to overall Claude avg)
        records = [
            {"date": TODAY, "size": "M", "model": "claude-sonnet-5-5", "result": "pass", "score": 1.0,
             "tokens": 10000, "rounds": 0},  # legacy missing cli -> is_claude_record True
            {"date": TODAY, "size": "L", "cli": "claude", "model": "claude-sonnet-5-5", "result": "pass",
             "score": 1.0, "tokens": 30000, "rounds": 0},  # overall claude avg = (10000 + 30000) / 2 = 20000
            {"date": TODAY, "size": "M", "cli": "agy", "model": "gemini-4-carbon-medium", "result": "pass",
             "score": 1.0, "tokens": 8000, "rounds": 0},  # passed M -> saves M claude avg (10000)
            {"date": TODAY, "size": "S", "cli": "agy", "model": "claude-sonnet-5-5-high", "result": "pass",
             "score": 0.9, "tokens": 5000, "rounds": 0},  # cli=agy (not claude!), size S has no claude avg -> overall avg (20000)
            {"date": TODAY, "size": "M", "cli": "agy", "model": "gemini-4-carbon-medium", "result": "fail",
             "score": 0.0, "tokens": 9000, "rounds": 2},  # failed offloaded -> counted in offloaded_total, NOT saved
        ]
        savings = route.claude_tokens_saved(records)
        self.assertEqual(2, savings["offloaded_passed"])
        self.assertEqual(3, savings["offloaded_total"])
        self.assertEqual(2, savings["claude_tasks"])
        self.assertEqual(5, savings["total_tasks"])
        self.assertAlmostEqual(40.0, savings["offload_pct"])
        self.assertAlmostEqual(40000.0, savings["claude_tokens"])
        self.assertAlmostEqual(30000.0, savings["saved_tokens"])
        self.assertAlmostEqual(20000.0, savings["by_size"]["S"]["saved_tokens"])
        self.assertIsNone(savings["by_size"]["S"]["claude_avg"])
        self.assertAlmostEqual(10000.0, savings["by_size"]["M"]["saved_tokens"])
        self.assertAlmostEqual(10000.0, savings["by_size"]["M"]["claude_avg"])

        # Zero Claude records fallback: uses passed offloaded record's own tokens (or 0.0 if None)
        no_claude = [
            {"date": TODAY, "size": "S", "cli": "agy", "model": "gemini", "result": "pass", "tokens": 4500},
            {"date": TODAY, "size": "M", "cli": "agy", "model": "gemini", "result": "pass", "tokens": None},
        ]
        s_fallback = route.claude_tokens_saved(no_claude)
        self.assertAlmostEqual(4500.0, s_fallback["saved_tokens"])
        self.assertEqual(2, s_fallback["offloaded_passed"])

        # Render in cmd_stats and cmd_dashboard
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            dash_file = data_dir / "dashboard.html"
            stats_out = io.StringIO()
            with mock.patch.object(route, "DATA", data_dir), \
                    mock.patch.object(route, "DASHBOARD", dash_file), \
                    mock.patch.object(route, "load_scores", return_value=records), \
                    mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80.0}):
                with contextlib.redirect_stdout(stats_out):
                    route.cmd_stats(mock.Mock(), self.DIAL_CFG)
                with contextlib.redirect_stdout(io.StringIO()):
                    route.cmd_dashboard(mock.Mock(), self.DIAL_CFG)
            txt = stats_out.getvalue()
            self.assertIn("claude savings", txt)
            self.assertIn("dial: balanced (weight 0.25)", txt)
            self.assertIn("30,000", txt)
            html_txt = dash_file.read_text(encoding="utf-8")
            self.assertIn("<h2>Claude savings &amp; dial</h2>", html_txt)
            self.assertIn("balanced", html_txt)
            self.assertIn("30,000", html_txt)


class TokenSavingsTests(unittest.TestCase):
    REVIEWERS = {"reviewers": {"claude": {"model": "opus", "firstPassBySize": {"S": "sonnet", "M": "sonnet"},
                                          "verifierBySize": {"S": "sonnet"}}}}

    @staticmethod
    def completed(stdout, returncode=0):
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="err")

    def run_claude_with(self, stdout, returncode=0):
        with mock.patch.object(review.subprocess, "run", return_value=self.completed(stdout, returncode)), \
                mock.patch.object(review, "executable", return_value="claude"), \
                mock.patch.object(review, "claude_env", return_value={}):
            return review.run_claude("p", Path("."), "m")

    def test_run_claude_parses_text_and_tokens(self):
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 2}
        self.assertEqual(("ok", 20), self.run_claude_with(json.dumps({"result": " ok ", "usage": usage})))

    def test_run_claude_without_usage_has_no_tokens(self):
        self.assertEqual(("ok", None), self.run_claude_with(json.dumps({"result": "ok"})))

    def test_run_claude_exits_on_bad_json_error_flag_or_exit_code(self):
        for stdout, code in (("not json", 0), (json.dumps({"result": "boom", "is_error": True}), 0),
                             (json.dumps({"result": "ok"}), 1)):
            with self.assertRaises(SystemExit):
                self.run_claude_with(stdout, code)

    def test_reviewer_model_by_size(self):
        pick = lambda role, size: review.reviewer_model(self.REVIEWERS, role, size)  # noqa: E731
        self.assertEqual(("sonnet", "sonnet"), (pick("firstPass", "S"), pick("verifier", "S")))
        self.assertEqual(("sonnet", "opus"), (pick("firstPass", "M"), pick("verifier", "M")))
        for size in ("L", "XL", None):
            self.assertEqual(("opus", "opus"), (pick("firstPass", size), pick("verifier", size)))
        self.assertEqual("opus", review.reviewer_model({"reviewers": {"claude": {"model": "opus"}}}, "firstPass", "S"))

    def test_first_pass_uses_sized_model_and_returns_tokens(self):
        info = {"routed_size": "S", "model": "gemini"}
        cfg = {"reviewers": {**self.REVIEWERS["reviewers"], "agy": {"model": "g"}}}
        with mock.patch.object(review, "run_claude", return_value=("r", 7)) as run:
            self.assertEqual(("r", "claude / sonnet", 7),
                             review.first_pass("p", Path("."), Path("plan.md"), info, cfg))
        self.assertEqual("sonnet", run.call_args.args[2])

    def run_review_tokens(self, first, verifier_result, earlier="", score=True, plan_out=None):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "t.md"
            plan.write_text("# t\n\n## Effort\n- Size: S\n\n## Routing\n- Routed size: S\n- CLI: claude\n- Model: m\n"
                            + earlier, encoding="utf-8")
            with mock.patch.object(review, "git", return_value="x"), \
                    mock.patch.object(review, "load_config", return_value=self.REVIEWERS), \
                    mock.patch.object(review, "diff_size", return_value=(1, 1)), \
                    mock.patch.object(review, "first_pass", return_value=first), \
                    mock.patch.object(review, "run_claude", return_value=verifier_result) as verifier, \
                    mock.patch.object(review, "record_score", return_value="scored") as record, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                review.run_review(plan, "master", 0, score=score)
            if plan_out is not None:
                plan_out.append(plan.read_text(encoding="utf-8"))
        return record.call_args.args[-1] if record.called else None, verifier, out.getvalue()

    def test_review_tokens_sum_first_pass_and_verifier(self):
        verified = "## Checklist\nok\n## Confirmed\nNone.\n\nVERDICT: PASS; BUGS: 0"
        stats, verifier, out = self.run_review_tokens(("## Findings\n1. High a.py:1 x\n", "claude / sonnet", 10),
                                                      (verified, 5))
        self.assertEqual(15, stats["review_tokens"])
        self.assertEqual("sonnet", verifier.call_args.args[2])
        self.assertIn("review tokens (claude): 15", out)

    def test_review_tokens_none_for_agy_and_clean_first_pass(self):
        clean = "## Checklist\n1. MET — ok\n\n## Findings\nNo issues found.\n"
        stats, verifier, _ = self.run_review_tokens((clean, "agy / m", None), ("", None))
        verifier.assert_not_called()
        self.assertIsNone(stats["review_tokens"])
        stats, _, _ = self.run_review_tokens((clean, "claude / sonnet", 9), ("", None))
        self.assertEqual(9, stats["review_tokens"])

    def test_agy_first_pass_counts_only_verifier_tokens(self):
        verified = "## Checklist\nok\n## Confirmed\nNone.\n\nVERDICT: PASS; BUGS: 0"
        stats, _, _ = self.run_review_tokens(("## Findings\n1. High a.py:1 x\n", "agy / m", None), (verified, 4))
        self.assertEqual(4, stats["review_tokens"])

    def test_review_tokens_add_up_across_rounds(self):
        verified = "## Checklist\nok\n## Confirmed\nNone.\n\nVERDICT: PASS; BUGS: 0"
        stats, _, _ = self.run_review_tokens(("## Findings\n1. High a.py:1 x\n", "claude / sonnet", 10), (verified, 5),
                                             earlier="- Review tokens: 20\n")
        self.assertEqual(35, stats["review_tokens"])

    def test_unscored_review_keeps_its_tokens_in_the_plan(self):
        verified = "## Checklist\nok\n## Confirmed\nNone.\n\nVERDICT: PASS; BUGS: 0"
        plans = []
        stats, _, _ = self.run_review_tokens(("## Findings\n1. High a.py:1 x\n", "claude / sonnet", 10), (verified, 5),
                                             earlier="- Review tokens: 20\n", score=False, plan_out=plans)
        self.assertIsNone(stats)
        self.assertIn("- Review tokens: 35", plans[0])

    def test_savings_include_review_tokens_and_net(self):
        records = [{"cli": "claude", "size": "M", "tokens": 1000, "result": "pass", "review_tokens": 50},
                   {"cli": "agy", "size": "M", "result": "pass", "review_tokens": 100},
                   {"cli": "agy", "size": "M", "result": "pass"}]
        savings = route.claude_tokens_saved(records)
        self.assertEqual(150, savings["review_tokens"])
        self.assertEqual(2000 - 150, savings["net_saved_tokens"])

    def test_review_diff_excludes_lock_files_but_scope_still_sees_them(self):
        cfg = {"reviewDiffExclude": ["**/package-lock.json"]}
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
            run("init", "-q"); run("config", "user.email", "t@t"); run("config", "user.name", "t")
            (repo / "a.py").write_text("1\n"); run("add", "."); run("commit", "-qm", "base")
            run("tag", "base")
            (repo / "a.py").write_text("2\n"); (repo / "package-lock.json").write_text("{}\n")
            run("add", "."); run("commit", "-qm", "work")
            diff, excluded = review.review_diff("base", repo, cfg)
            self.assertIn("a.py", diff)
            self.assertNotIn("package-lock.json", diff)
            self.assertEqual(["package-lock.json"], excluded)
            self.assertEqual(2, review.diff_size("base", repo)[0])
            (repo / "package-lock.json").write_text("{\"a\":1}\n"); run("commit", "-qam", "lock only")
            run("tag", "base2", "HEAD")
            (repo / "package-lock.json").write_text("{\"a\":2}\n"); run("commit", "-qam", "lock only 2")
            diff, excluded = review.review_diff("base2", repo, cfg)
            self.assertIn("package-lock.json", diff)
            self.assertEqual([], excluded)

    def test_scope_note_lists_excluded_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "t.md"
            plan.write_text("# t\n\n## Effort\n- Size: S\n\n## Routing\n- CLI: claude\n- Model: m\n", encoding="utf-8")
            seen = {}
            def fake_first_pass(prompt, *args):
                seen["prompt"] = prompt
                return "## Checklist\n1. MET\n\n## Findings\nNo issues found.\n", "agy / m", None
            with mock.patch.object(review, "git", return_value="x"), \
                    mock.patch.object(review, "review_diff", return_value=("DIFF", ["yarn.lock", "a.Designer.cs"])), \
                    mock.patch.object(review, "load_config", return_value=self.REVIEWERS), \
                    mock.patch.object(review, "diff_size", return_value=(3, 9)), \
                    mock.patch.object(review, "first_pass", side_effect=fake_first_pass), \
                    mock.patch.object(review, "record_score", return_value="scored"), \
                    contextlib.redirect_stdout(io.StringIO()):
                review.run_review(plan, "master", 0)
        self.assertIn("Not shown in the diff (lock/generated files): yarn.lock, a.Designer.cs", seen["prompt"])

    def test_implementer_env_disables_hooks(self):
        self.assertEqual({"CLAUDE_CODE_REVIEW_ACTIVE": "1", "MODEL_ROUTER_HEADLESS": "1"}, pipeline.HEADLESS_ENV)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "t"}, clear=True):
            env = route.claude_env(**pipeline.HEADLESS_ENV)
        self.assertEqual("1", env["MODEL_ROUTER_HEADLESS"])
        self.assertEqual("1", env["CLAUDE_CODE_REVIEW_ACTIVE"])

    def test_stop_hook_is_silent_when_headless(self):
        import learn
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "t.jsonl"
            entries = [{"type": "user", "message": {"content": "do it"}},
                       {"type": "assistant", "message": {"content": [
                           {"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/src/a.py"}}]}}]
            transcript.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
            payload = json.dumps({"transcript_path": str(transcript)})
            outputs = {}
            for headless in (False, True):
                env = {"MODEL_ROUTER_HEADLESS": "1"} if headless else {}
                with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", io.StringIO(payload)), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    if not headless:
                        os.environ.pop("MODEL_ROUTER_HEADLESS", None)
                    learn.cmd_stop_hook(None)
                outputs[headless] = out.getvalue()
        self.assertIn("block", outputs[False])
        self.assertEqual("", outputs[True])

    def test_learner_needs_min_scores(self):
        text = "## Effort\n- Size: M\n- Risk: low\n- Work: feature\n- Tags: a\n"
        cfg = {**LEARNER_CFG, "learner": {**LEARNER_CFG["learner"], "minScores": 30}}
        for count, learned in ((29, False), (30, True)):
            records = [{"model": "gemini", "size": "M", "score": 0.9, "date": TODAY, "cli": "agy", "result": "pass"}
                       for _ in range(count)]
            reasons = []
            with mock.patch.object(route, "quota_remaining", return_value={"Gemini": 80}), \
                    mock.patch.object(route, "load_scores", return_value=records), \
                    mock.patch.object(route, "date", FixedDate), \
                    mock.patch.object(learner, "date", FixedDate):
                route.select_target(cfg, route.plan_info(text), 1, reasons, [], repo="app")
            self.assertEqual(not learned, "learner off: %d of 30 scores" % count in reasons)


class RunStatusTests(unittest.TestCase):
    SINCE = route.datetime(2026, 12, 12, 10, 0, 0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(route, "DATA", Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def running(self, started="2026-12-12T10:01:00", pid=None):
        route.write_run_status("r--t", status=route.RUNNING, pid=pid or os.getpid(), started=started)

    def test_write_merges_fields(self):
        route.write_run_status("r--t", status=route.RUNNING, pid=1)
        route.write_run_status("r--t", status="PASS", result="ok")
        self.assertEqual({"status": "PASS", "pid": 1, "result": "ok"}, route.read_run_status("r--t"))

    def test_key_includes_the_repo(self):
        self.assertNotEqual(route.run_key("app-a", "t"), route.run_key("app-b", "t"))

    def test_own_process_is_alive(self):
        self.assertTrue(route.pid_alive(os.getpid()))

    def test_wait_returns_once_the_run_ends(self):
        self.running()
        sleeps = []

        def finish(_):
            sleeps.append(1)
            route.write_run_status("r--t", status="PASS", result="branch ai/t")

        self.assertEqual("PASS", route.wait_for_run("r--t", self.SINCE, sleep=finish)["status"])
        self.assertEqual(1, len(sleeps))

    def test_wait_ignores_an_earlier_runs_verdict(self):
        route.write_run_status("r--t", status="STOPPED", pid=1, started="2026-12-12T09:00:00")

        def new_run(_):
            route.write_run_status("r--t", status="PASS", pid=2, started="2026-12-12T10:02:00")

        self.assertEqual("PASS", route.wait_for_run("r--t", self.SINCE, sleep=new_run)["status"])

    def test_wait_waits_for_the_file_to_appear(self):
        def appear(_):
            route.write_run_status("r--t", status="FAIL", pid=2, started="2026-12-12T10:02:00")

        self.assertEqual("FAIL", route.wait_for_run("r--t", self.SINCE, sleep=appear)["status"])

    def test_old_verdict_inside_the_slack_is_ignored(self):
        # An earlier run started 1 minute before wait and already stopped; the new run then starts
        route.write_run_status("r--t", status="STOPPED", pid=1, started="2026-12-12T09:59:00")

        def new_run(_):
            route.write_run_status("r--t", status="PASS", pid=2, started="2026-12-12T10:00:30")

        self.assertEqual(("PASS", 2), tuple(route.wait_for_run("r--t", self.SINCE, sleep=new_run)[k]
                                            for k in ("status", "pid")))

    def test_run_seen_running_before_wait_counts_when_it_ends(self):
        route.write_run_status("r--t", status=route.RUNNING, pid=os.getpid(), started="2026-12-12T09:59:30")

        def finish(_):
            route.write_run_status("r--t", status="FAIL")

        self.assertEqual("FAIL", route.wait_for_run("r--t", self.SINCE, sleep=finish)["status"])

    def test_pipeline_and_wait_build_the_same_key(self):
        repo = Path(self.tmp.name) / "app"
        (repo / ".plans").mkdir(parents=True)
        for name in ("app", None):
            with mock.patch.object(route, "repo_name", return_value=name):
                self.assertEqual(route.run_key_for_plan(repo / ".plans" / "t.md"), route.run_key_for_repo(repo, "t"))

    def test_key_without_git_uses_the_folder_name(self):
        with mock.patch.object(route, "repo_name", side_effect=FileNotFoundError("git")):
            self.assertEqual("app--t", route.run_key_for_repo(Path(self.tmp.name) / "app", "t"))

    def test_wait_on_a_missing_folder_exits_cleanly(self):
        args = mock.Mock(task="t", repo=str(Path(self.tmp.name) / "missing"))
        with self.assertRaises(SystemExit) as ctx:
            route.cmd_wait(args, {})
        self.assertIn("is not a folder", str(ctx.exception.code))

    def test_wait_gives_up_when_no_run_starts(self):
        ticks = iter(range(0, 10_000, 100))
        with self.assertRaises(SystemExit):
            route.wait_for_run("r--t", self.SINCE, start_timeout=250, sleep=lambda _: None, clock=lambda: next(ticks))

    def test_wait_marks_a_dead_running_process_crashed(self):
        self.running(pid=999999)
        with mock.patch.object(route, "pid_alive", return_value=False):
            status = route.wait_for_run("r--t", self.SINCE, sleep=lambda _: self.fail("must not wait"))
        self.assertEqual("crashed", status["status"])

    def test_verdict_written_just_before_exit_is_not_overwritten(self):
        self.running()
        real_read = route.read_run_status
        reads = []

        def read(key):
            reads.append(key)
            if len(reads) == 2:  # the pipeline wrote its verdict between the first read and the pid check
                route.write_run_status(key, status="PASS")
            return real_read(key)

        with mock.patch.object(route, "pid_alive", return_value=False), \
                mock.patch.object(route, "read_run_status", side_effect=read):
            self.assertEqual("PASS", route.wait_for_run("r--t", self.SINCE, sleep=lambda _: None)["status"])

    def test_wait_times_out_on_a_run_that_never_ends(self):
        self.running()
        ticks = iter(range(0, 10_000, 100))
        with self.assertRaises(SystemExit):
            route.wait_for_run("r--t", self.SINCE, timeout=250, sleep=lambda _: None, clock=lambda: next(ticks))

    def test_read_retries_while_the_file_is_locked(self):
        self.running()
        real = Path.read_text
        calls = []

        def locked_once(path, *a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError("in use")
            return real(path, *a, **k)

        with mock.patch.object(Path, "read_text", locked_once), mock.patch.object(route.time, "sleep"):
            self.assertEqual(route.RUNNING, route.read_run_status("r--t")["status"])

    def run_main(self, outcome):
        plan = Path(self.tmp.name) / "repo" / ".plans" / "t.md"
        argv = ["pipeline.py", str(plan), "--base", "master"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(pipeline, "run_key_for_plan", return_value="repo--t"), \
                mock.patch.object(pipeline, "load_config", return_value={"notify": {"enabled": False}}), \
                mock.patch.object(pipeline, "notify"), \
                mock.patch.object(pipeline, "run", side_effect=outcome):
            try:
                pipeline.main()
            except SystemExit:
                pass
        return route.read_run_status("repo--t")

    def test_pipeline_records_its_verdict(self):
        status = self.run_main(lambda args, cfg: ("PASS", "branch ai/t, 0 fix rounds"))
        self.assertEqual(("PASS", "branch ai/t, 0 fix rounds", os.getpid()),
                         (status["status"], status["result"], status["pid"]))
        self.assertIsNotNone(status["ended"])

    def test_pipeline_records_a_stop(self):
        def stop(args, cfg):
            raise SystemExit("doctor failed, nothing started")
        status = self.run_main(stop)
        self.assertEqual(("STOPPED", "doctor failed, nothing started"), (status["status"], status["result"]))

    def test_dry_run_is_recorded(self):
        self.assertEqual("DRY_RUN", self.run_main(lambda args, cfg: None)["status"])


if __name__ == "__main__":
    unittest.main()
