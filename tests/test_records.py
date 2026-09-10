import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tracker"))

FIXTURES = ROOT / "tests" / "fixtures"


class TrackerHomeCase(unittest.TestCase):
    """Each test gets its own tracker home via the documented env override."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("CLAUDE_USAGE_TRACKER_HOME")
        os.environ["CLAUDE_USAGE_TRACKER_HOME"] = self._tmp.name
        self.home = Path(self._tmp.name)

        import common
        import report
        import session_end
        import statusline_capture
        for module in (common, session_end, report, statusline_capture):
            importlib.reload(module)
        self.common = common
        self.session_end = session_end
        self.report = report
        self.statusline = statusline_capture

    def tearDown(self):
        if self._old is None:
            os.environ.pop("CLAUDE_USAGE_TRACKER_HOME", None)
        else:
            os.environ["CLAUDE_USAGE_TRACKER_HOME"] = self._old
        self._tmp.cleanup()

    def read_usage(self):
        path = self.home / "usage.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class UpsertTests(TrackerHomeCase):
    def test_second_session_end_replaces_the_first(self):
        """SessionEnd can fire twice (e.g. /clear then exit).

        The later, more complete record must win instead of being dropped.
        """
        path = self.home / "usage.jsonl"
        first = {"session_id": "s1", "tokens": {"input_tokens": 10}, "estimated_cost_usd": 1.5}
        second = {"session_id": "s1", "tokens": {"input_tokens": 99}, "estimated_cost_usd": None}
        other = {"session_id": "s2", "tokens": {"input_tokens": 1}}

        self.session_end.upsert_jsonl(path, first)
        self.session_end.upsert_jsonl(path, other)
        self.session_end.upsert_jsonl(path, second)

        records = self.read_usage()
        self.assertEqual(len(records), 2)
        by_id = {r["session_id"]: r for r in records}
        self.assertEqual(by_id["s1"]["tokens"]["input_tokens"], 99)
        # A cost captured earlier must not be lost by the replacement.
        self.assertEqual(by_id["s1"]["estimated_cost_usd"], 1.5)
        self.assertEqual(by_id["s2"]["tokens"]["input_tokens"], 1)

    def test_collapses_pre_existing_duplicates(self):
        path = self.home / "usage.jsonl"
        path.write_text(
            json.dumps({"session_id": "s1", "n": 1}) + "\n"
            + json.dumps({"session_id": "s1", "n": 2}) + "\n",
            encoding="utf-8",
        )
        self.session_end.upsert_jsonl(path, {"session_id": "s1", "n": 3})
        records = self.read_usage()
        self.assertEqual([r["n"] for r in records], [3])


class RecordTests(TrackerHomeCase):
    def test_missing_transcript_is_flagged_not_zeroed(self):
        record = self.session_end.build_record({
            "session_id": "gone",
            "transcript_path": str(FIXTURES / "does-not-exist.jsonl"),
            "cwd": "/home/dev/my-app",
            "reason": "exit",
        })
        self.assertFalse(record["transcript_available"])
        self.assertEqual(record["models"], {})
        markdown = self.session_end.render_session_md(record)
        self.assertIn("Unavailable", markdown)
        self.assertIn("not the same as zero usage", markdown)

    def test_record_uses_transcript_metadata(self):
        record = self.session_end.build_record({
            "session_id": "s-side",
            "transcript_path": str(FIXTURES / "sidechain.jsonl"),
            "cwd": "",
            "reason": "clear",
        })
        self.assertTrue(record["transcript_available"])
        self.assertEqual(record["git_branch"], "feature/analytics")
        self.assertEqual(record["claude_code_version"], "2.1.267")
        # cwd was empty in the hook payload and recovered from the transcript.
        self.assertEqual(record["cwd"], "/home/dev/my-app")
        self.assertEqual(record["project"], "my-app")
        self.assertEqual(record["started_at"], "2026-09-10T09:59:00Z")
        self.assertEqual(record["subagent_tokens"]["input_tokens"], 21)
        self.assertEqual(record["tokens"]["input_tokens"], 31)

    def test_session_markdown_renders_subagents(self):
        record = self.session_end.build_record({
            "session_id": "s-side",
            "transcript_path": str(FIXTURES / "sidechain.jsonl"),
            "cwd": "/home/dev/my-app",
        })
        markdown = self.session_end.render_session_md(record)
        self.assertIn("## Subagents", markdown)
        self.assertIn("claude-sonnet-example", markdown)
        self.assertNotIn("<synthetic>", markdown)


class ReportTests(TrackerHomeCase):
    def write_records(self, records):
        path = self.home / "usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
        )

    def test_multi_model_cost_is_reported_not_silently_dropped(self):
        self.write_records([
            {
                "session_id": "single",
                "ended_at": "2026-09-10T10:00:00Z",
                "transcript_available": True,
                "tokens": {"input_tokens": 10, "output_tokens": 1,
                           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
                "models": {"claude-opus-example": {"input_tokens": 10, "output_tokens": 1,
                                                   "cache_creation_input_tokens": 0,
                                                   "cache_read_input_tokens": 0}},
                "estimated_cost_usd": 2.0,
            },
            {
                "session_id": "mixed",
                "ended_at": "2026-09-10T11:00:00Z",
                "transcript_available": True,
                "tokens": {"input_tokens": 20, "output_tokens": 2,
                           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
                "models": {
                    "claude-opus-example": {"input_tokens": 10},
                    "claude-sonnet-example": {"input_tokens": 10},
                },
                "estimated_cost_usd": 5.0,
            },
        ])
        text = self.report.build_report().read_text()

        self.assertIn("Captured estimated cost: **$7.00**", text)
        self.assertIn(
            "could not be attributed to a single model: **$5.00** across **1** session(s)",
            text,
        )
        self.assertIn("lower bound", text)

    def test_missing_transcript_sessions_are_surfaced(self):
        self.write_records([
            {
                "session_id": "gone",
                "ended_at": "2026-09-10T10:00:00Z",
                "transcript_available": False,
                "tokens": {},
                "models": {},
            }
        ])
        text = self.report.build_report().read_text()
        self.assertIn("Sessions with no readable transcript: **1**", text)
        self.assertIn("_no transcript_", text)

    def test_recent_sessions_sorted_by_instant(self):
        self.write_records([
            {"session_id": "a", "ended_at": "2026-09-10T00:30:00Z", "project": "aaa",
             "tokens": {}, "models": {}, "transcript_available": True},
            {"session_id": "b", "ended_at": "2026-09-10T01:00:00+05:30", "project": "bbb",
             "tokens": {}, "models": {}, "transcript_available": True},
        ])
        text = self.report.build_report().read_text()
        # `a` is the later instant, so it must come first in "Recent sessions".
        self.assertLess(text.index("`aaa`"), text.index("`bbb`"))


class StatuslineTests(TrackerHomeCase):
    def snapshot_path(self, session_id="s1"):
        return self.home / "snapshots" / f"{session_id}.json"

    def payload(self, cost=None, session_id="s1"):
        data = {"session_id": session_id, "version": "2.1.267",
                "model": {"id": "claude-opus-5", "display_name": "Opus"},
                "context_window": {"used_percentage": 67.4}}
        if cost is not None:
            data["cost"] = cost
        return data

    def test_costless_render_does_not_erase_captured_cost(self):
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "0"
        self.statusline.maybe_write(self.payload(cost={"total_cost_usd": 4.82}))
        self.statusline.maybe_write(self.payload(cost=None))
        stored = json.loads(self.snapshot_path().read_text())
        self.assertEqual(stored["cost"]["total_cost_usd"], 4.82)

    def test_cumulative_counters_never_go_backwards(self):
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "0"
        self.statusline.maybe_write(self.payload(cost={"total_cost_usd": 4.82, "total_duration_ms": 60000}))
        self.statusline.maybe_write(self.payload(cost={"total_cost_usd": 0.0, "total_duration_ms": 0}))
        stored = json.loads(self.snapshot_path().read_text())
        self.assertEqual(stored["cost"]["total_cost_usd"], 4.82)
        self.assertEqual(stored["cost"]["total_duration_ms"], 60000)

    def test_unchanged_render_does_not_rewrite_the_snapshot(self):
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "0"
        payload = self.payload(cost={"total_cost_usd": 1.0})
        self.statusline.maybe_write(payload)
        first = self.snapshot_path().stat().st_mtime_ns
        for _ in range(5):
            self.statusline.maybe_write(payload)
        self.assertEqual(self.snapshot_path().stat().st_mtime_ns, first)

    def test_throttles_writes_within_the_minimum_interval(self):
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "600"
        self.statusline.maybe_write(self.payload(cost={"total_cost_usd": 1.0}))
        before = self.snapshot_path().stat().st_mtime_ns
        # Context percentage moved but cost did not: not worth a write yet.
        payload = self.payload(cost={"total_cost_usd": 1.0})
        payload["context_window"]["used_percentage"] = 71.1
        self.statusline.maybe_write(payload)
        self.assertEqual(self.snapshot_path().stat().st_mtime_ns, before)

    def test_cost_change_is_written_even_when_throttled(self):
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "600"
        self.statusline.maybe_write(self.payload(cost={"total_cost_usd": 1.0}))
        self.statusline.maybe_write(self.payload(cost={"total_cost_usd": 2.5}))
        stored = json.loads(self.snapshot_path().read_text())
        self.assertEqual(stored["cost"]["total_cost_usd"], 2.5)

    def test_render_tolerates_missing_and_odd_fields(self):
        self.assertIn("Opus", self.statusline.render(self.payload(cost={"total_cost_usd": 1.0})))
        self.assertIn("$?", self.statusline.render({"model": {}, "cost": {}}))
        self.assertIn("ctx 67%", self.statusline.render(self.payload(cost={})))
        self.assertIn("ctx ?%", self.statusline.render({"context_window": {"used_percentage": None}}))

    def tearDown(self):
        os.environ.pop("CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL", None)
        super().tearDown()


if __name__ == "__main__":
    unittest.main()
