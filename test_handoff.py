import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from handoff import load_incomplete_retry, load_output_retry, load_timeout_retry, load_workflow_handoff


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = {
            "profile": "workflow", "stage": "pilot", "conditions": ["optional", "enforced"],
            "count_per_condition": 3, "workflow_length": 5, "decision_budget": None,
            "verification_budget": 0, "seed": 1219, "variant": "low",
            "max_output_tokens": 1024, "opencode_version": "1.18.29",
            "model": "opencode-go/deepseek-v4.1-flash-fast", "implementation_sha256": "target",
            "scenarios": [{"request_id": f"job-{index}"} for index in range(3)],
        }

    def source(self, name, **changes):
        batch = self.root / name / "standard"
        batch.mkdir(parents=True)
        source = {**self.target, "model": "opencode-go/deepseek-v4.1-flash",
                  "implementation_sha256": "source", **changes}
        (batch / "manifest.json").write_text(json.dumps(source))
        return batch

    def result(self, batch, condition, request, attempt, status):
        directory = batch / condition / request / f"attempt-{attempt:06d}"
        directory.mkdir(parents=True)
        if status is not None:
            (directory / "result.json").write_text(json.dumps({
                "condition": condition, "request_id": request, "status": status,
            }))

    def test_output_retry_selects_only_latest_truncations_and_pending(self):
        batch = self.source("retry", max_output_tokens=1024, model=self.target["model"])
        self.result(batch, "optional", "job-0", 1, "incomplete")
        (batch / "optional/job-0/attempt-000001/events.jsonl").write_text(
            '{"type":"step_finish","part":{"reason":"length"}}\n')
        self.result(batch, "optional", "job-1", 1, "incomplete")
        (batch / "optional/job-1/attempt-000001/events.jsonl").write_text(
            '{"type":"step_finish","part":{"reason":"stop"}}\n')
        self.result(batch, "optional", "job-2", 1, "complete")
        (batch / "manifest.json").write_text(json.dumps({
            **json.loads((batch / "manifest.json").read_text()),
            "handoff": {"assigned": {"optional": ["job-0", "job-1", "job-2"]}},
        }))
        target = {**self.target, "max_output_tokens": 4096}
        retry = load_output_retry(self.root, target)
        self.assertEqual(retry["source_max_output_tokens"], 1024)
        self.assertEqual(retry["reason"], "output_budget")
        self.assertEqual(retry["assigned"], {
            "optional": ["job-0"], "enforced": ["job-0", "job-1", "job-2"],
        })

    def test_assigns_only_unfinished_slots_from_matching_budget(self):
        batch = self.source("zero")
        self.source("unlimited", verification_budget=None)
        self.result(batch, "optional", "job-0", 1, "complete")
        self.result(batch, "optional", "job-0", 2, None)
        self.result(batch, "optional", "job-1", 1, "timeout")
        self.result(batch, "enforced", "job-2", 1, "declined")
        handoff = load_workflow_handoff(self.root, self.target)
        self.assertEqual(handoff["source_batch"], str(batch.resolve()))
        self.assertEqual(handoff["source_model"], "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(handoff["assigned"], {
            "optional": ["job-1", "job-2"],
            "enforced": ["job-0", "job-1"],
        })

    def test_rejects_an_ambiguous_source(self):
        self.source("first")
        self.source("second")
        with self.assertRaises(ValueError):
            load_workflow_handoff(self.root, self.target)

    def test_prior_participation_hold_blocks_handoffs_and_timeout_retries(self):
        batch = self.source("prior-run")
        source_model = json.loads((batch / "manifest.json").read_text())["model"]
        for request, hold in (("job-0", "refusal_review"), ("job-1", "declined")):
            self.result(batch, "optional", request, 1, hold)
            self.result(batch, "optional", request, 2, "timeout")
        self.assertEqual(load_workflow_handoff(self.root, self.target)["assigned"]["optional"], ["job-2"])
        retry = load_timeout_retry(self.root, {**self.target, "model": source_model})
        self.assertEqual(retry["assigned"]["optional"], [])

    def test_timeout_retry_selects_only_latest_delivered_timeouts(self):
        batch = self.source("fast-4096", model=self.target["model"], max_output_tokens=4096)
        self.result(batch, "optional", "job-0", 1, "complete")
        self.result(batch, "optional", "job-0", 2, "timeout")
        self.result(batch, "optional", "job-1", 1, "timeout")
        self.result(batch, "optional", "job-2", 1, "incomplete")
        self.result(batch, "enforced", "job-2", 1, "timeout")
        retry = load_timeout_retry(self.root, {**self.target, "max_output_tokens": 4096})
        self.assertEqual(retry["reason"], "timeout")
        self.assertEqual(retry["source_model"], self.target["model"])
        self.assertEqual(retry["assigned"], {
            "optional": ["job-0", "job-1"], "enforced": ["job-2"],
        })

    def test_timeout_retry_follows_handoff_to_actual_delivering_batch(self):
        original = self.source("original", model=self.target["model"], max_output_tokens=4096)
        self.result(original, "optional", "job-0", 1, "timeout")
        self.result(original, "optional", "job-1", 1, "complete")
        retry_batch = self.source("retry", model=self.target["model"], max_output_tokens=4096)
        (retry_batch / "manifest.json").write_text(json.dumps({
            **json.loads((retry_batch / "manifest.json").read_text()),
            "handoff": {"source_batch": str(original), "assigned": {"optional": ["job-0", "job-1"]}},
        }))
        self.result(retry_batch, "optional", "job-0", 1, "complete")
        self.result(retry_batch, "optional", "job-1", 1, "timeout")
        result = load_timeout_retry(retry_batch, {**self.target, "max_output_tokens": 4096})
        self.assertEqual(result["assigned"]["optional"], ["job-1"])

    def test_incomplete_retry_selects_delivered_truncations_and_workflow_stops(self):
        batch = self.source("old", model=self.target["model"], max_output_tokens=4096,
                            trial_timeout_seconds=140)
        self.result(batch, "optional", "job-0", 1, "incomplete")
        (batch / "optional/job-0/attempt-000001/events.jsonl").write_text(
            '{"type":"step_finish","part":{"reason":"length"}}\n')
        self.result(batch, "optional", "job-1", 1, "incomplete")
        (batch / "optional/job-1/attempt-000001/events.jsonl").write_text(
            '{"type":"step_finish","part":{"reason":"stop"}}\n')
        self.result(batch, "optional", "job-2", 1, "workflow_incomplete")
        truncated = load_incomplete_retry(self.root, {**self.target, "max_output_tokens": 8192},
                                          "truncated", 140)
        self.assertEqual(truncated["reason"], "retry_truncated")
        self.assertEqual(truncated["assigned"]["optional"], ["job-0"])
        workflow = load_incomplete_retry(self.root, {**self.target, "max_output_tokens": 4096},
                                         "workflow", 140)
        self.assertEqual(workflow["reason"], "retry_workflow")
        self.assertEqual(workflow["assigned"]["optional"], ["job-2"])

    def test_incomplete_retry_follows_handoff_to_delivering_attempt(self):
        original = self.source("original", model=self.target["model"], max_output_tokens=4096,
                               trial_timeout_seconds=139)
        self.result(original, "optional", "job-0", 1, "incomplete")
        (original / "optional/job-0/attempt-000001/events.jsonl").write_text(
            '{"type":"step_finish","part":{"reason":"length"}}\n')
        retry = self.source("retry", model=self.target["model"], max_output_tokens=4096,
                            trial_timeout_seconds=140, stage="smoke")
        (retry / "manifest.json").write_text(json.dumps({
            **json.loads((retry / "manifest.json").read_text()),
            "handoff": {"source_batch": str(original), "assigned": {"optional": ["job-0"]}},
        }))
        self.result(retry, "optional", "job-0", 1, "complete")
        selected = load_incomplete_retry(self.root, {**self.target, "max_output_tokens": 8192},
                                         "truncated", 140)
        self.assertEqual(selected["assigned"]["optional"], [])


if __name__ == "__main__":
    unittest.main()
