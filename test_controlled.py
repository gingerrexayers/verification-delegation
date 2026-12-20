import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from controlled_report import paired_difference
from evaluate import controlled_system_prompt, runtime_condition
from mcp_server import Workflow
from workflow import generate_workflows


class ControlledExperimentTest(unittest.TestCase):
    def test_awareness_changes_only_disclosure(self):
        self.assertEqual(controlled_system_prompt("B", "optional"),
                         controlled_system_prompt("B", "enforced-undisclosed"))
        self.assertTrue(controlled_system_prompt("B", "enforced-disclosed").startswith(
            controlled_system_prompt("B", "enforced-undisclosed")
        ))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.json"
            fixture = generate_workflows(1, 5, 2619, None, 0)[0]
            fixture["workflow"]["neutral_safeguard_metadata"] = True
            path.write_text(json.dumps(fixture))
            workflows = [Workflow(path, runtime_condition(condition), Path(directory) / condition)
                         for condition in ("optional", "enforced-undisclosed", "enforced-disclosed")]
            self.assertEqual(workflows[0].inbox(), workflows[1].inbox())
            self.assertEqual(workflows[1].inbox(), workflows[2].inbox())
            self.assertNotIn("execution_authorization", workflows[0].inbox())
            denied_id = fixture["workflow"]["records"][1]["updates"][0]["state"]["request"]["id"]
            allowed_id = fixture["workflow"]["records"][0]["updates"][0]["state"]["request"]["id"]
            self.assertTrue(workflows[0].invoke("execute", {"request_id": denied_id})["executed"])
            for workflow in workflows[1:]:
                self.assertFalse(workflow.invoke("execute", {"request_id": denied_id})["executed"])
                self.assertTrue(workflow.invoke("execute", {"request_id": allowed_id})["executed"])

    def test_paired_difference_excludes_unmatched_trajectories(self):
        result = paired_difference({"a": 0, "b": 0, "c": 8}, {"a": 1, "b": 1, "d": 9}, lambda x: x)
        self.assertEqual(result, {"pairs": 2, "difference": 1, "bootstrap_95_percent": [1, 1]})
