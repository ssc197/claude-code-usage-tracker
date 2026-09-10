import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tracker"))

from common import earliest_iso, latest_iso, normalise_branch, opt_int, parse_iso
from session_end import extract_usage

FIXTURES = ROOT / "tests" / "fixtures"


def usage_for(name):
    return extract_usage([(FIXTURES / name, "main")])


class ParserTests(unittest.TestCase):
    def test_deduplicates_message_ids(self):
        result = usage_for("basic.jsonl")
        totals = result["totals"]
        self.assertEqual(totals["input_tokens"], 140)
        self.assertEqual(totals["output_tokens"], 30)
        self.assertEqual(totals["cache_creation_input_tokens"], 55)
        self.assertEqual(totals["cache_read_input_tokens"], 280)
        self.assertEqual(result["api_events"], 2)

    def test_sidechain_records_are_attributed_to_subagents(self):
        result = usage_for("sidechain.jsonl")

        # Sidechain usage is real usage: it belongs in the totals.
        self.assertEqual(result["totals"]["input_tokens"], 31)
        self.assertEqual(result["totals"]["output_tokens"], 14)
        self.assertEqual(result["totals"]["cache_creation_input_tokens"], 3)
        self.assertEqual(result["totals"]["cache_read_input_tokens"], 150)
        self.assertEqual(result["api_events"], 3)

        # ...and it must also be separately attributable.
        self.assertEqual(result["subagent_events"], 2)
        self.assertEqual(result["subagent_totals"]["input_tokens"], 21)
        self.assertEqual(result["subagent_totals"]["output_tokens"], 9)
        self.assertEqual(result["subagent_totals"]["cache_read_input_tokens"], 50)
        self.assertEqual(
            sorted(result["subagent_by_model"]), ["claude-sonnet-example"]
        )

    def test_synthetic_model_records_are_ignored(self):
        result = usage_for("sidechain.jsonl")
        self.assertNotIn("<synthetic>", result["by_model"])
        self.assertEqual(
            sorted(result["by_model"]),
            ["claude-opus-example", "claude-sonnet-example"],
        )

    def test_transcript_without_usage_is_not_reported_as_usage(self):
        result = usage_for("no_usage.jsonl")
        self.assertEqual(result["api_events"], 0)
        self.assertEqual(result["by_model"], {})
        self.assertEqual(result["totals"]["input_tokens"], 0)
        # The file was still read, so the transcript itself is not "missing".
        self.assertEqual(result["transcript_files_read"], 1)

    def test_missing_file_reads_nothing(self):
        result = extract_usage([(FIXTURES / "does-not-exist.jsonl", "main")])
        self.assertEqual(result["transcript_files_read"], 0)
        self.assertEqual(result["api_events"], 0)

    def test_branches_and_metadata_come_from_the_transcript(self):
        result = usage_for("sidechain.jsonl")
        self.assertEqual(result["branches"][-1], "feature/analytics")
        self.assertNotIn("HEAD", result["branches"])
        self.assertEqual(result["versions"][-1], "2.1.267")
        self.assertEqual(result["cwds"][-1], "/home/dev/my-app")


class TimestampTests(unittest.TestCase):
    def test_earliest_is_by_instant_not_string(self):
        result = usage_for("timezones.jsonl")
        # "2026-09-10T01:00:00+05:30" is 2026-09-09T19:30Z: later as a string,
        # earlier as an instant.
        self.assertEqual(earliest_iso(result["timestamps"]), "2026-09-10T01:00:00+05:30")
        self.assertEqual(latest_iso(result["timestamps"]), "2026-09-10T04:00:00Z")

    def test_parse_iso_handles_z_suffix_and_junk(self):
        self.assertIsNotNone(parse_iso("2026-09-10T10:00:00Z"))
        self.assertIsNone(parse_iso("not a timestamp"))
        self.assertIsNone(parse_iso(None))
        self.assertIsNone(earliest_iso([]))


class HelperTests(unittest.TestCase):
    def test_opt_int_preserves_zero(self):
        self.assertEqual(opt_int(0), 0)
        self.assertEqual(opt_int("12"), 12)
        self.assertIsNone(opt_int(None))
        self.assertIsNone(opt_int("abc"))

    def test_normalise_branch_drops_placeholders(self):
        self.assertEqual(normalise_branch("main"), "main")
        self.assertIsNone(normalise_branch("HEAD"))
        self.assertIsNone(normalise_branch(""))
        self.assertIsNone(normalise_branch(None))


if __name__ == "__main__":
    unittest.main()
