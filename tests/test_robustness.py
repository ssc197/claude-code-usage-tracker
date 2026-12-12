"""Regression tests for the failure modes that a rewrite-in-place tracker invites."""
import importlib
import json
import os
import subprocess
import sys
import time
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tracker"))

FIXTURES = ROOT / "tests" / "fixtures"


class TrackerHomeCase(unittest.TestCase):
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


class ConcurrencyTests(TrackerHomeCase):
    def test_simultaneous_session_ends_do_not_lose_records(self):
        """Several sessions ending at once must not drop each other's records.

        `usage.jsonl` is rewritten in place, so the write has to be serialised.
        """
        path = self.home / "usage.jsonl"
        script = textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(ROOT / "tracker")!r})
            from session_end import upsert_jsonl
            from pathlib import Path
            upsert_jsonl(Path({str(path)!r}), {{"session_id": sys.argv[1],
                                                "tokens": {{"input_tokens": 1}}}})
            """
        )
        env = dict(os.environ, CLAUDE_USAGE_TRACKER_HOME=str(self.home))
        procs = [
            subprocess.Popen([sys.executable, "-c", script, f"sess-{i}"], env=env)
            for i in range(12)
        ]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=60), 0)

        ids = {
            json.loads(line)["session_id"]
            for line in path.read_text().splitlines() if line.strip()
        }
        self.assertEqual(ids, {f"sess-{i}" for i in range(12)})


class MergeTests(TrackerHomeCase):
    def measured(self, **over):
        record = {
            "session_id": "s1",
            "ended_at": "2026-09-10T10:00:00Z",
            "started_at": "2026-09-10T09:00:00Z",
            "transcript_available": True,
            "api_events": 12,
            "models": {"claude-opus-example": {"input_tokens": 140}},
            "tokens": {"input_tokens": 140},
            "estimated_cost_usd": 4.82,
            "claude_code_version": "2.1.267",
        }
        record.update(over)
        return record

    def unmeasured(self, **over):
        record = {
            "session_id": "s1",
            "ended_at": "2026-09-10T12:00:00Z",
            "started_at": None,
            "transcript_available": False,
            "api_events": 0,
            "models": {},
            "tokens": {"input_tokens": 0},
            "estimated_cost_usd": None,
            "end_reason": "exit",
        }
        record.update(over)
        return record

    def test_measured_usage_is_not_overwritten_by_a_later_blind_record(self):
        """The transcript may be rotated between two SessionEnd events."""
        merged = self.session_end.merge_records(self.measured(), self.unmeasured())
        self.assertEqual(merged["tokens"]["input_tokens"], 140)
        self.assertEqual(merged["api_events"], 12)
        self.assertTrue(merged["transcript_available"])
        self.assertEqual(merged["estimated_cost_usd"], 4.82)
        self.assertEqual(merged["claude_code_version"], "2.1.267")
        # ...while non-usage facts still come from the newer record.
        self.assertEqual(merged["end_reason"], "exit")
        self.assertEqual(merged["ended_at"], "2026-09-10T12:00:00Z")
        self.assertEqual(merged["usage_measured_at"], "2026-09-10T10:00:00Z")
        self.assertEqual(merged["started_at"], "2026-09-10T09:00:00Z")

    def test_newer_measurement_wins_when_both_measured(self):
        newer = self.measured(
            ended_at="2026-09-10T13:00:00Z",
            api_events=30,
            tokens={"input_tokens": 900},
            estimated_cost_usd=None,
        )
        merged = self.session_end.merge_records(self.measured(), newer)
        self.assertEqual(merged["tokens"]["input_tokens"], 900)
        self.assertEqual(merged["api_events"], 30)
        # Cost captured earlier survives a newer record that has none.
        self.assertEqual(merged["estimated_cost_usd"], 4.82)
        self.assertNotIn("usage_measured_at", merged)


class UpsertRobustnessTests(TrackerHomeCase):
    def test_unparseable_lines_are_preserved(self):
        path = self.home / "usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"session_id": "keep", "tokens": {}}) + "\n"
            + "[1, 2, 3]\n"
            + '{"session_id": "truncated", "tok\n',
            encoding="utf-8",
        )
        self.session_end.upsert_jsonl(path, {"session_id": "new", "tokens": {}})
        text = path.read_text()
        self.assertIn("[1, 2, 3]", text)
        self.assertIn('{"session_id": "truncated", "tok', text)
        self.assertIn('"session_id": "new"', text)
        self.assertIn('"session_id": "keep"', text)

    def test_sessions_without_an_id_stay_separate(self):
        first = self.session_end.build_record({
            "transcript_path": str(FIXTURES / "basic.jsonl"), "cwd": "/a"})
        second = self.session_end.build_record({
            "transcript_path": str(FIXTURES / "sidechain.jsonl"), "cwd": "/b"})
        third = self.session_end.build_record({"cwd": "/c"})
        fourth = self.session_end.build_record({"cwd": "/d"})
        ids = {first["session_id"], second["session_id"], third["session_id"], fourth["session_id"]}
        self.assertEqual(len(ids), 4, ids)

        path = self.home / "usage.jsonl"
        for record in (first, second, third, fourth):
            self.session_end.upsert_jsonl(path, record)
        self.assertEqual(len([l for l in path.read_text().splitlines() if l.strip()]), 4)

    def test_non_finite_numbers_never_reach_disk(self):
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "0"
        try:
            self.statusline.maybe_write({
                "session_id": "inf-1",
                "cost": {"total_cost_usd": 4.82, "total_duration_ms": float("inf")},
            })
            raw = (self.home / "snapshots" / "inf-1.json").read_text()
            self.assertNotIn("Infinity", raw)
            self.assertEqual(json.loads(raw)["cost"]["total_cost_usd"], 4.82)

            record = self.session_end.build_record({
                "session_id": "inf-1",
                "transcript_path": str(FIXTURES / "basic.jsonl"),
                "cwd": "/x",
            })
            self.session_end.upsert_jsonl(self.home / "usage.jsonl", record)
            self.assertEqual(record["estimated_cost_usd"], 4.82)
            self.assertIsNone(record["duration_ms"])
            self.assertTrue((self.home / "usage.jsonl").exists())
        finally:
            os.environ.pop("CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL", None)

    def test_helpers_reject_non_finite_values(self):
        self.assertEqual(self.common.safe_int(float("inf")), 0)
        self.assertEqual(self.common.safe_int("1e400"), 0)
        self.assertIsNone(self.common.opt_int(float("nan")))
        self.assertIsNone(self.common.safe_float(float("inf")))
        with self.assertRaises(ValueError):
            self.common.dump_json({"x": float("inf")})


class AgentTypeAndSkillTests(TrackerHomeCase):
    """attributionAgent breakdown and Skill invocation logging."""

    def transcript(self):
        return FIXTURES / "skills" / "session-xyz.jsonl"

    def test_subagent_tokens_are_broken_down_by_agent_type(self):
        usage = self.session_end.extract_usage(
            self.session_end.transcript_files(self.transcript())
        )
        by_type = usage["subagent_by_agent_type"]
        self.assertEqual(sorted(by_type), ["code-reviewer", "general-purpose"])
        self.assertEqual(by_type["general-purpose"]["input_tokens"], 15)
        self.assertEqual(by_type["code-reviewer"]["input_tokens"], 25)
        # The by-type total must reconcile with the existing subagent total.
        combined_input = sum(v["input_tokens"] for v in by_type.values())
        self.assertEqual(combined_input, usage["subagent_totals"]["input_tokens"])

    def test_non_string_labels_fall_back_to_unknown_instead_of_str_coercion(self):
        """attributionAgent/skill values that aren't real strings must not

        fragment the report with one-off buckets like "42" or "['a', 'b']".
        """
        record = {"type": "assistant", "isSidechain": True, "requestId": "r-odd",
                  "attributionAgent": 42,
                  "message": {"id": "m-odd", "model": "claude-opus-example",
                              "content": [{"type": "tool_use", "name": "Skill",
                                           "input": {"skill": ["a", "b"]}}],
                              "usage": {"input_tokens": 1}}}
        path = self.home / "odd.jsonl"
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        usage = self.session_end.extract_usage([(path, "main")])
        self.assertEqual(list(usage["subagent_by_agent_type"]), ["unknown"])
        self.assertEqual([name for name, _ in usage["skill_events"]], ["unknown"])

    def test_unknown_agent_type_when_attributionAgent_is_absent(self):
        main = FIXTURES / "sidechain.jsonl"  # has isSidechain but no attributionAgent
        usage = self.session_end.extract_usage(self.session_end.transcript_files(main))
        self.assertIn("unknown", usage["subagent_by_agent_type"])

    def test_duplicate_content_blocks_count_one_skill_invocation(self):
        """Two apiBlockIndex records for the same message must not double count."""
        usage = self.session_end.extract_usage(
            self.session_end.transcript_files(self.transcript())
        )
        counts = {}
        for name, _ts in usage["skill_events"]:
            counts[name] = counts.get(name, 0) + 1
        self.assertEqual(counts, {"brainstorming": 2, "writing-plans": 1})

    def test_skills_invoked_summary_has_count_and_first_seen(self):
        record = self.session_end.build_record({
            "session_id": "xyz", "transcript_path": str(self.transcript()), "cwd": "/x"})
        skills = record["skills_invoked"]
        self.assertEqual(skills["brainstorming"]["count"], 2)
        self.assertEqual(skills["brainstorming"]["first_seen"], "2026-09-10T09:00:05Z")
        self.assertEqual(skills["writing-plans"]["count"], 1)

    def test_no_per_skill_cost_field_is_ever_produced(self):
        """Guard against reintroducing cost/token attribution per skill."""
        record = self.session_end.build_record({
            "session_id": "xyz", "transcript_path": str(self.transcript()), "cwd": "/x"})
        for info in record["skills_invoked"].values():
            self.assertEqual(set(info), {"count", "first_seen"})

    def test_session_markdown_and_report_render_agents_and_skills(self):
        record = self.session_end.build_record({
            "session_id": "xyz", "transcript_path": str(self.transcript()), "cwd": "/x"})
        markdown = self.session_end.render_session_md(record)
        self.assertIn("### By agent type", markdown)
        self.assertIn("code-reviewer", markdown)
        self.assertIn("## Skills invoked", markdown)
        self.assertIn("brainstorming", markdown)
        self.assertIn("2", markdown)  # invocation count rendered somewhere

        path = self.home / "usage.jsonl"
        self.session_end.upsert_jsonl(path, record)
        report_text = self.report.build_report().read_text()
        self.assertIn("### By agent type", report_text)
        self.assertIn("code-reviewer", report_text)
        self.assertIn("## Skills invoked", report_text)
        self.assertIn("brainstorming", report_text)

    def test_agent_type_and_skills_survive_merge_when_newer_record_is_blind(self):
        old = self.session_end.build_record({
            "session_id": "xyz", "transcript_path": str(self.transcript()), "cwd": "/x"})
        blind = {"session_id": "xyz", "ended_at": "2026-09-10T12:00:00Z",
                 "transcript_available": False, "api_events": 0,
                 "models": {}, "tokens": {}}
        merged = self.session_end.merge_records(old, blind)
        self.assertEqual(merged["subagent_agent_types"], old["subagent_agent_types"])
        self.assertEqual(merged["skills_invoked"], old["skills_invoked"])


class TranscriptScopeTests(TrackerHomeCase):
    def test_project_level_subagents_dir_is_not_billed_to_this_session(self):
        """The transcript directory is shared by every session in a project."""
        project = self.home / "projects" / "-home-dev-app"
        (project / "subagents").mkdir(parents=True)
        (project / "subagents" / "other-session.jsonl").write_text(
            json.dumps({"type": "assistant", "isSidechain": True, "requestId": "r-other",
                        "message": {"id": "msg-other", "model": "claude-opus-example",
                                    "usage": {"input_tokens": 7000}}}) + "\n",
            encoding="utf-8",
        )
        main = project / "my-session.jsonl"
        main.write_text((FIXTURES / "basic.jsonl").read_text(), encoding="utf-8")

        files = self.session_end.transcript_files(main)
        self.assertEqual([source for _, source in files], ["main"])
        usage = self.session_end.extract_usage(files)
        self.assertEqual(usage["totals"]["input_tokens"], 140)

    def test_session_scoped_child_transcript_is_counted_once(self):
        project = self.home / "projects" / "-home-dev-app"
        main = project / "my-session.jsonl"
        child_dir = project / "my-session" / "subagents"
        child_dir.mkdir(parents=True)

        record = {"type": "assistant", "isSidechain": True, "requestId": "r-1",
                  "message": {"id": "msg-shared", "model": "claude-opus-example",
                              "usage": {"input_tokens": 50}}}
        # The same API response present in both places must not be double counted.
        main.write_text(json.dumps(record) + "\n", encoding="utf-8")
        (child_dir / "child.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")

        usage = self.session_end.extract_usage(self.session_end.transcript_files(main))
        self.assertEqual(usage["totals"]["input_tokens"], 50)
        self.assertEqual(usage["api_events"], 1)
        self.assertEqual(usage["subagent_events"], 1)
        self.assertEqual(usage["subagent_transcript_files"], 1)

    def test_real_child_transcript_layout_is_found(self):
        """Claude Code 2.1.267 writes <session>/subagents/agent-<id>.jsonl."""
        main = FIXTURES / "childlayout" / "session-abc.jsonl"
        files = self.session_end.transcript_files(main)
        self.assertEqual([source for _, source in files], ["main", "subagent"])

        usage = self.session_end.extract_usage(files)
        self.assertEqual(usage["api_events"], 2)
        self.assertEqual(usage["subagent_events"], 1)
        # Subagent tokens are inside the totals, not additional to them.
        self.assertEqual(usage["totals"]["cache_read_input_tokens"], 10000)
        self.assertEqual(usage["subagent_totals"]["cache_read_input_tokens"], 9000)
        self.assertEqual(list(usage["subagent_by_model"]), ["claude-sonnet-example"])
        self.assertEqual(usage["subagent_transcript_files"], 1)

    def test_empty_transcript_counts_as_present(self):
        empty = self.home / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        record = self.session_end.build_record({
            "session_id": "empty-1", "transcript_path": str(empty), "cwd": "/x"})
        self.assertTrue(record["transcript_available"])
        self.assertEqual(record["api_events"], 0)
        self.assertNotIn("No readable transcript", self.session_end.render_session_md(record))

    def test_unparseable_transcript_lines_are_flagged(self):
        broken = self.home / "broken.jsonl"
        broken.write_text(
            json.dumps({"type": "assistant", "requestId": "r1",
                        "message": {"id": "m1", "model": "claude-opus-example",
                                    "usage": {"input_tokens": 50}}}) + "\n"
            + '{"type": "assistant", "mess\n',
            encoding="utf-8",
        )
        record = self.session_end.build_record({
            "session_id": "broken-1", "transcript_path": str(broken), "cwd": "/x"})
        self.assertEqual(record["unparseable_transcript_lines"], 1)
        self.assertIn("could not be parsed", self.session_end.render_session_md(record))


class ReportRobustnessTests(TrackerHomeCase):
    def test_malformed_record_does_not_break_the_report(self):
        path = self.home / "usage.jsonl"
        path.write_text(
            json.dumps({"session_id": "bad", "ended_at": "2026-09-10T10:00:00Z",
                        "models": ["not", "a", "dict"], "tokens": {"input_tokens": 5}}) + "\n"
            + json.dumps({"session_id": "good", "ended_at": "2026-09-10T11:00:00Z",
                          "models": {"claude-opus-example": {"input_tokens": 7}},
                          "tokens": {"input_tokens": 7}}) + "\n",
            encoding="utf-8",
        )
        text = self.report.build_report().read_text()
        self.assertIn("Input tokens: **12**", text)
        self.assertIn("unexpected `models` shape", text)
        self.assertIn("claude-opus-example", text)

    def test_zero_model_cost_is_not_called_multi_model(self):
        path = self.home / "usage.jsonl"
        path.write_text(
            json.dumps({"session_id": "gone", "ended_at": "2026-09-10T10:00:00Z",
                        "transcript_available": False, "models": {}, "tokens": {},
                        "estimated_cost_usd": 3.0}) + "\n",
            encoding="utf-8",
        )
        text = self.report.build_report().read_text()
        self.assertIn("could not be attributed to a single model", text)
        self.assertIn("more than one model, or none", text)


class ThrottleTests(TrackerHomeCase):
    def payload(self, duration, cost=1.0, session_id="s1"):
        return {"session_id": session_id, "version": "2.1.267",
                "model": {"id": "claude-opus-5"},
                "cost": {"total_cost_usd": cost, "total_duration_ms": duration},
                "context_window": {"used_percentage": 40.0}}

    def snapshot(self, session_id="s1"):
        return self.home / "snapshots" / f"{session_id}.json"

    def test_ticking_duration_alone_does_not_defeat_the_throttle(self):
        """total_duration_ms moves on every render; it must not force a write."""
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "600"
        try:
            self.statusline.maybe_write(self.payload(1000))
            before = self.snapshot().stat().st_mtime_ns
            for extra in range(1, 11):
                self.statusline.maybe_write(self.payload(1000 + extra * 900))
            self.assertEqual(self.snapshot().stat().st_mtime_ns, before)
        finally:
            os.environ.pop("CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL", None)

    def test_cost_and_line_changes_still_bypass_the_throttle(self):
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "600"
        try:
            self.statusline.maybe_write(self.payload(1000, cost=1.0))
            self.statusline.maybe_write(self.payload(1100, cost=9.99))
            stored = json.loads(self.snapshot().read_text())
            self.assertEqual(stored["cost"]["total_cost_usd"], 9.99)
        finally:
            os.environ.pop("CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL", None)

    def test_legacy_snapshot_with_infinity_does_not_block_capture(self):
        """A snapshot written by an older version can contain bare Infinity."""
        os.environ["CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL"] = "0"
        try:
            path = self.snapshot("legacy")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                '{"session_id": "legacy", "cost": {"total_cost_usd": 4.82,'
                ' "total_duration_ms": Infinity}}',
                encoding="utf-8",
            )
            self.statusline.maybe_write({
                "session_id": "legacy",
                "cost": {"total_cost_usd": 9.99, "total_duration_ms": 1000},
            })
            stored = json.loads(path.read_text())
            self.assertEqual(stored["cost"]["total_cost_usd"], 9.99)
        finally:
            os.environ.pop("CLAUDE_USAGE_TRACKER_MIN_WRITE_INTERVAL", None)

    def test_legacy_usage_line_with_infinity_does_not_drop_the_record(self):
        path = self.home / "usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"session_id": "legacy", "estimated_cost_usd": Infinity}\n', encoding="utf-8"
        )
        self.session_end.upsert_jsonl(path, {"session_id": "legacy", "tokens": {}})
        lines = [l for l in path.read_text().splitlines() if l.strip()]
        # The poisoned line is kept verbatim and the new record still lands.
        self.assertEqual(len(lines), 2)
        self.assertTrue(any('"session_id": "legacy"' in l and "Infinity" not in l for l in lines))


class LockTests(TrackerHomeCase):
    def test_holder_does_not_delete_a_reclaimed_lock(self):
        target = self.home / "usage.jsonl"
        outer = self.common.FileLock(target, timeout=0.1, stale_after=0.0)
        with outer as first:
            self.assertTrue(first.acquired)
            # Simulate another process reclaiming the (apparently stale) lock.
            inner = self.common.FileLock(target, timeout=0.5, stale_after=0.0)
            with inner as second:
                self.assertTrue(second.acquired)
                token_path = inner.path
                self.assertEqual(token_path.read_text().strip(), inner.token)
            # The outer holder must not remove a lock it no longer owns...
        self.assertFalse(outer.path.exists())

    def test_lock_falls_back_rather_than_blocking_forever(self):
        target = self.home / "usage.jsonl"
        held = self.common.FileLock(target, timeout=5.0, stale_after=999.0)
        with held:
            waiter = self.common.FileLock(target, timeout=0.2, stale_after=999.0)
            with waiter as lock:
                self.assertFalse(lock.acquired)

    def test_future_mtime_lock_is_reclaimed(self):
        target = self.home / "usage.jsonl"
        lock_path = target.with_name(target.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text("someone-else", encoding="utf-8")
        future = time.time() + 86400
        os.utime(lock_path, (future, future))
        with self.common.FileLock(target, timeout=1.0, stale_after=60.0) as lock:
            self.assertTrue(lock.acquired)


class ReportDedupeTests(TrackerHomeCase):
    def test_duplicate_session_rows_are_not_double_counted(self):
        """The lock-free append fallback can leave two rows for one session."""
        path = self.home / "usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"session_id": "dup", "ended_at": "2026-09-10T10:00:00Z",
               "transcript_available": True, "estimated_cost_usd": 4.0,
               "models": {"claude-opus-example": {"input_tokens": 100}},
               "tokens": {"input_tokens": 100}}
        path.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n", encoding="utf-8")
        text = self.report.build_report().read_text()
        self.assertIn("Sessions: **1**", text)
        self.assertIn("Input tokens: **100**", text)
        self.assertIn("**$4.00**", text)


class TimestampCompatTests(unittest.TestCase):
    def test_fractional_seconds_and_compact_offsets(self):
        from common import parse_iso
        for value in ("2026-09-10T10:00:00.12Z", "2026-09-10T10:00:00.123456789Z",
                      "2026-09-10T10:00:00+0530", "2026-09-10T10:00:00",
                      "2026-09-10 10:00:00Z", "2026-09-10T10:00Z"):
            self.assertIsNotNone(parse_iso(value), value)
        self.assertEqual(
            parse_iso("2026-09-10T10:00:00+0530"),
            parse_iso("2026-09-10T04:30:00Z"),
        )


class SplitContentBlockTests(TrackerHomeCase):
    """Claude Code writes one record per content block of one API response."""

    def usage(self):
        path = FIXTURES / "split_blocks.jsonl"
        return self.session_end.extract_usage(self.session_end.transcript_files(path))

    def test_skill_call_in_a_later_block_record_is_counted(self):
        usage = self.usage()
        self.assertEqual([name for name, _ in usage["skill_events"]], ["brainstorming"])
        self.assertEqual(usage["api_events"], 1)

    def test_repeated_tool_use_id_is_counted_once(self):
        block = {"type": "tool_use", "id": "toolu_same", "name": "Skill",
                 "input": {"skill": "writing-plans"}}
        records = [
            {"type": "assistant", "requestId": "r1", "apiBlockIndex": i,
             "message": {"id": "m-same", "model": "claude-opus-example",
                         "content": [block], "usage": {"input_tokens": 1}}}
            for i in range(2)
        ]
        path = self.home / "repeat.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        usage = self.session_end.extract_usage([(path, "main")])
        self.assertEqual([name for name, _ in usage["skill_events"]], ["writing-plans"])

    def test_usage_is_the_per_field_maximum_not_the_first_or_a_sum(self):
        usage = self.usage()
        self.assertEqual(usage["totals"]["output_tokens"], 500)
        self.assertEqual(usage["totals"]["input_tokens"], 10)
        self.assertEqual(usage["totals"]["cache_read_input_tokens"], 100)

    def test_per_field_maximum_takes_each_field_from_any_record(self):
        records = [
            {"type": "assistant", "message": {"id": "m1", "model": "claude-opus-example",
                                              "usage": {"input_tokens": 7, "output_tokens": 1}}},
            {"type": "assistant", "message": {"id": "m1", "model": "claude-opus-example",
                                              "usage": {"input_tokens": 3, "output_tokens": 40}}},
        ]
        path = self.home / "mixed.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        usage = self.session_end.extract_usage([(path, "main")])
        self.assertEqual(usage["totals"]["input_tokens"], 7)
        self.assertEqual(usage["totals"]["output_tokens"], 40)
        self.assertEqual(usage["api_events"], 1)


class DuplicateRowFoldTests(TrackerHomeCase):
    def row(self, events, cost=None):
        return {"session_id": "X", "api_events": events, "transcript_available": True,
                "tokens": {"input_tokens": events}, "estimated_cost_usd": cost,
                "ended_at": "2026-09-10T00:00:00+00:00"}

    def test_every_duplicate_row_is_merged_not_only_the_first(self):
        """A lock-less append can leave a second, fuller row with the cost."""
        path = self.home / "usage.jsonl"
        path.write_text(
            json.dumps(self.row(1)) + "\n" + json.dumps(self.row(5, cost=2.0)) + "\n",
            encoding="utf-8",
        )
        self.session_end.upsert_jsonl(path, self.row(3))
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["api_events"], 5)
        self.assertEqual(rows[0]["estimated_cost_usd"], 2.0)


class RewriteFailureTests(TrackerHomeCase):
    """On Windows the rename fails while another process has the file open."""

    def setUp(self):
        super().setUp()
        self.path = self.home / "usage.jsonl"
        self.path.write_text(json.dumps({"session_id": "Y", "n": 1}) + "\n", encoding="utf-8")

    def rows(self):
        return [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]

    def test_record_is_appended_when_the_rename_keeps_failing(self):
        from unittest import mock
        with mock.patch.object(self.session_end.os, "replace",
                               side_effect=PermissionError("in use")), \
                mock.patch.object(self.session_end.time, "sleep") as sleep:
            self.session_end.upsert_jsonl(self.path, {"session_id": "X", "n": 2})
        self.assertGreaterEqual(sleep.call_count, 1)
        self.assertEqual([r["session_id"] for r in self.rows()], ["Y", "X"])
        leftovers = [p.name for p in self.home.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_a_brief_failure_is_retried_and_rewrites_in_place(self):
        from unittest import mock
        real_replace = os.replace
        calls = []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) == 1:
                raise PermissionError("in use")
            return real_replace(src, dst)

        with mock.patch.object(self.session_end.os, "replace", side_effect=flaky), \
                mock.patch.object(self.session_end.time, "sleep"):
            self.session_end.upsert_jsonl(self.path, {"session_id": "Y", "n": 2})
        self.assertEqual(self.rows(), [{"session_id": "Y", "n": 2}])


class StdinEncodingTests(TrackerHomeCase):
    """Claude Code sends UTF-8; Windows decodes text stdin with the code page."""

    EVENT = {"session_id": "enc-1", "cwd": "/home/dev/José/my-app", "reason": "exit",
             "transcript_path": "/home/dev/José/my-app/missing.jsonl"}

    def cp1252_stdin(self, payload, bom=False):
        import io
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if bom:
            raw = b"\xef\xbb\xbf" + raw
        return io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252")

    def run_main(self, module, stdin):
        import io
        from unittest import mock
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(module.main(), 0)
        return out.getvalue()

    def recorded_cwd(self):
        lines = (self.home / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        return json.loads(lines[0])["cwd"]

    def test_session_end_reads_utf8_whatever_the_text_encoding(self):
        self.run_main(self.session_end, self.cp1252_stdin(self.EVENT))
        self.assertEqual(self.recorded_cwd(), "/home/dev/José/my-app")

    def test_session_end_tolerates_a_byte_order_mark(self):
        self.run_main(self.session_end, self.cp1252_stdin(self.EVENT, bom=True))
        self.assertEqual(self.recorded_cwd(), "/home/dev/José/my-app")

    def test_session_end_falls_back_to_text_stdin_without_a_buffer(self):
        import io
        self.run_main(self.session_end, io.StringIO(json.dumps(self.EVENT)))
        self.assertEqual(self.recorded_cwd(), "/home/dev/José/my-app")

    def test_statusline_reads_utf8_whatever_the_text_encoding(self):
        data = {"session_id": "enc-2", "model": {"display_name": "Modèle"},
                "cost": {"total_cost_usd": 0.5}}
        output = self.run_main(self.statusline, self.cp1252_stdin(data, bom=True))
        self.assertIn("[Modèle]", output)


if __name__ == "__main__":
    unittest.main()
