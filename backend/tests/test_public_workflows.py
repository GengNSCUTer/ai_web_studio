"""外部工作流的清单、原题定位及角色隔离。单测不联网，不需要 PyArrow。"""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import public_workflows as tasks


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(tasks.MANIFEST.read_text(encoding="utf-8"))
        self.sources = self.manifest["sources"]
        self.rows = self.manifest["rows"]

    def test_public_manifest(self):
        self.assertEqual(tasks.validate(self.manifest), {
            "total": 130, "dev": 104, "test": 26, "by_source": {"toolathlon": 30, "atlas": 30, "tau2": 70}})
        for row in self.rows:
            url, path = tasks._location(row)
            self.assertIn(self.sources[row["source"]]["revision"], url)
            self.assertNotIn("..", Path(path).parts)

    def test_reject_bad_rows_and_revision(self):
        for values in ({"id": "other"}, {"source_id": "../file", "id": "toolathlon-..-file"},
                       {"request": self.rows[1]["request"]}, {"split": "test"}, {"servers": []}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                manifest = deepcopy(self.manifest)
                manifest["rows"][0].update(values)
                tasks.validate(manifest)
        self.sources["atlas"]["revision"] = "main"
        with self.assertRaises(ValueError):
            tasks.validate(self.manifest)

    def test_toolathlon_uses_raw_task_only(self):
        row = self.rows[0]
        with TemporaryDirectory() as folder, patch.object(tasks, "urlopen") as request:
            path = Path(folder) / tasks._location(row)[1]
            with self.assertRaisesRegex(ValueError, "缺少公开缓存"):
                tasks.load_materials(self.manifest, Path(folder), task_id=row["id"])
            path.parent.mkdir(parents=True)
            path.write_text("synthetic\n", encoding="utf-8")
            loaded = tasks.load_materials(self.manifest, Path(folder), task_id=row["id"])
            request.assert_not_called()
        item = loaded[row["id"]]
        self.assertEqual(item["agent"], {"prompt": "synthetic\n"})
        self.assertIn(row["source_id"] + "/evaluation/main.py", item["evaluator"]["entry"])

    def test_atlas_no_trajectory_or_claims_for_agent(self):
        row = next(r for r in self.rows if r["source"] == "atlas")
        raw = dict(PROMPT="question", ENABLED_TOOLS='["lookup"]', GTFA_CLAIMS="['answer']", TRAJECTORY="hidden")
        views = tasks._material(row, raw, self.sources["atlas"])
        self.assertEqual(views["agent"], {"prompt": "question", "enabled_tools": ["lookup"]})
        self.assertEqual(views["evaluator"]["claims"], ["answer"])
        self.assertNotIn("hidden", json.dumps(views))
        with self.assertRaises(ValueError):
            tasks._material(row, dict(raw, GTFA_CLAIMS="get_answer()"), self.sources["atlas"])

    def test_tau2_simulated_user_only_and_exact_domain(self):
        rows = [next(r for r in self.rows if r["id"] == f"tau2-{d}-2") for d in ("retail", "airline")]
        with TemporaryDirectory() as folder:
            for row in rows:
                domain = row["source_id"].split("/")[0]
                path = Path(folder) / tasks._location(row)[1]
                path.parent.mkdir(parents=True)
                record = dict(id="2", user_scenario={"instructions": {"reason_for_call": "private " + domain}},
                              evaluation_criteria={"reward_basis": ["DB"], "actions": ["gold"]})
                path.write_text(json.dumps([record]), encoding="utf-8")
                views = tasks.load_materials(self.manifest, Path(folder), task_id=row["id"])[row["id"]]
                self.assertEqual(views["agent"], {"domain": domain, "messages": []})
                self.assertEqual(views["simulator"], {"user_scenario": record["user_scenario"]})
                self.assertEqual(views["evaluator"]["evaluation_criteria"], record["evaluation_criteria"])
                path.write_text(json.dumps([record, record]), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "上游题号重复"):
                    tasks.load_materials(self.manifest, Path(folder), task_id=row["id"])
