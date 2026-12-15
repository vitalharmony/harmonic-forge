#!/usr/bin/env python3
"""Tests for require_local_times.py (harmonic-forge#1951)."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import require_local_times as hook  # noqa: E402

REPO = HERE.parents[1]
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


class Base(unittest.TestCase):
    def setUp(self):
        # check_zone_literals exempts only instance.py and its own test, so the
        # zone comes from the instance module's own default via its reader.
        patcher = mock.patch.object(hook.instance, "timezone",
                                    return_value=(ZoneInfo(hook.instance.DEFAULT_TIMEZONE), True))
        patcher.start()
        self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def transcript(self, *texts: str) -> str:
        path = Path(self._tmp.name) / "t.jsonl"
        entries = [{"type": "user", "message": {"content": "go"}}]
        entries += [{"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}}
                    for t in texts]
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        return str(path)

    def decide(self, text: str, **extra):
        return hook.decide({"transcript_path": self.transcript(text), **extra}, now=NOW)

    def found(self, text: str):
        return hook.find_bare_utc(text, now=NOW)


class IssueCases(Base):
    def test_case_1_an_iso_utc_receipt_time_blocks_and_names_the_local_time(self):
        verdict, reason = self.decide("auto-AE is ON until 2026-12-15T16:09:52Z.")
        self.assertEqual(verdict, "block")
        self.assertIn("8:09 AM PST (16:09Z)", reason)
        self.assertIn("harmonic-forge#1951", reason)

    def test_case_2_a_time_with_its_local_time_on_the_same_line_passes(self):
        self.assertEqual(self.decide("FORCE grant usable until 8:09 AM PST (16:09Z).")[0], "allow")

    def test_case_3_a_time_inside_a_fenced_block_or_inline_code_passes(self):
        fenced = "Receipt:\n```\nuntil 2026-12-15T16:09:52Z\n```\nDone."
        self.assertEqual(self.decide(fenced)[0], "allow")
        self.assertEqual(self.decide("The stored value is `2026-12-15T16:09:52Z`.")[0], "allow")

    def test_the_refusal_asks_for_the_local_time_not_backticks(self):
        """Preclose reforge pass 1 #1: the refusal never offers code as the general fix."""
        reason = self.decide("until 2026-12-15T16:09:52Z")[1]
        self.assertNotIn("backticks", reason)
        self.assertIn("local time on the same line", reason)

    def test_case_4_a_reply_with_no_utc_time_passes(self):
        self.assertEqual(self.decide("Merged at 82a831a0; nothing else owed.")[0], "allow")


class Matching(Base):
    def test_an_iso_time_is_one_match_never_also_its_seconds(self):
        self.assertEqual(self.found("until 2026-12-15T16:09:52Z"),
                         [("2026-12-15T16:09:52Z", "8:09 AM PST (16:09Z)")])

    def test_a_space_separated_iso_time_labelled_utc_is_one_match(self):
        self.assertEqual(self.found("expired 2026-12-15 16:09:52 UTC"),
                         [("2026-12-15 16:09:52 UTC", "8:09 AM PST (16:09Z)")])

    def test_a_plus_zero_offset_is_a_match(self):
        self.assertEqual(len(self.found("at 2026-12-15T16:09:52+00:00")), 1)

    def test_a_bare_hhmmz_and_a_labelled_time_match(self):
        self.assertEqual([m for m, _ in self.found("ends 16:09Z")], ["16:09Z"])
        self.assertEqual([m for m, _ in self.found("ends 16:09 UTC")], ["16:09 UTC"])
        self.assertEqual([m for m, _ in self.found("ends 4 PM GMT")], ["4 PM GMT"])

    def test_a_count_or_a_version_before_utc_is_not_a_time(self):
        self.assertEqual(self.found("the 10 UTC sites"), [])
        self.assertEqual(self.found("Python 3.12 UTC handling"), [])

    def test_a_sha_fragment_is_not_a_time(self):
        self.assertEqual(self.found("a SHA such as 05f3Z9 and commit 05f3Z"), [])

    def test_another_lines_local_time_does_not_exempt_this_line(self):
        text = "first until 8:09 AM PST (16:09Z)\nsecond until 2026-12-15T18:00:00Z"
        self.assertEqual([m for m, _ in self.found(text)], ["2026-12-15T18:00:00Z"])

    def test_another_day_is_named_with_its_date(self):
        self.assertEqual(self.found("at 2026-12-17T01:30:00Z"),
                         [("2026-12-17T01:30:00Z", "Wed Dec 16 5:30 PM PST (01:30Z)")])

    def test_an_impossible_clock_value_is_skipped(self):
        self.assertEqual(self.found("at 27:99Z"), [])


class PassOneFixes(Base):
    """Preclose pass 1 (harmonic-forge#1951 sticky-wicket PATCH, comment 7726180695)."""

    def test_a_dst_receipt_paired_with_pdt_passes_on_the_day_before(self):
        before = datetime(2026, 3, 7, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(hook.find_bare_utc("until Sun Mar 8 4:00 PM PDT (23:00Z)", before), [])

    def test_a_dst_receipt_across_the_utc_date_rollover_passes(self):
        late = datetime(2026, 3, 8, 23, 30, tzinfo=timezone.utc)
        self.assertEqual(hook.find_bare_utc("until 5:30 PM PDT (00:30Z)", late), [])

    def test_an_evening_bare_time_is_shown_on_its_own_day(self):
        evening = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(hook.find_bare_utc("The CI run finished at 16:09Z.", evening),
                         [("16:09Z", "8:09 AM PST (16:09Z)")])

    def test_an_unreadable_zone_setting_allows(self):
        with mock.patch.object(hook.instance, "timezone", side_effect=ValueError("bad zone")):
            self.assertEqual(self.decide("FORCE usable until 8:09 AM PST (16:09Z)")[0], "allow")
            self.assertEqual(self.decide("until 2026-12-15T16:09:52Z")[0], "allow")

    def test_the_payloads_final_message_is_read_when_the_transcript_lacks_it(self):
        path = self.transcript("earlier: all clear")
        payload = {"transcript_path": path,
                   "last_assistant_message": "until 2026-12-15T16:09:52Z"}
        self.assertEqual(hook.decide(payload, now=NOW)[0], "block")

    def test_a_utc_label_with_a_nonzero_offset_is_another_zone(self):
        self.assertEqual(self.found("until 16:09 UTC+05:00"), [])

    def test_a_lowercase_rfc3339_time_matches(self):
        self.assertEqual(len(self.found("until 2026-12-15t16:09:52z")), 1)

    def test_an_unclosed_indented_fence_hides_what_follows_by_design(self):
        """Pass 2 sticky-wicket: allow-biased, a miss costs one nudge, a false
        block repeats; pass 1's at-most-three-spaces rule is reverted."""
        text = "    ~~~ ordinary indented line\n\nExpires at 16:09Z."
        self.assertEqual(self.found(text), [])

    def test_a_fence_inside_a_blockquote_is_code(self):
        self.assertEqual(self.found("> ```\n> Expires at 16:09Z.\n> ```"), [])

    def test_a_fence_nested_in_a_list_item_is_code(self):
        """Pass 2: a false block repeats on every retry, so code reads allow-biased."""
        text = ("1. Check the grant:\n   - Run this:\n\n     ```\n"
                "     force-grant: usable, expires 2026-12-15T16:09:52Z\n     ```\n\nDone.")
        self.assertEqual(self.found(text), [])
        self.assertEqual(self.found("10. Log:\n    ```\n    started 2026-12-15T16:09:52Z\n    ```"), [])

    def test_an_indented_code_block_is_code(self):
        self.assertEqual(self.found("Output:\n\n    expires 2026-12-15T16:09:52Z\n"), [])

    def test_a_nested_blockquote_fence_closes_and_later_prose_is_scanned(self):
        text = "> > ```\n> > code\n> > ```\n\nExpires at 2026-12-15T16:09:52Z."
        self.assertEqual([m for m, _ in self.found(text)], ["2026-12-15T16:09:52Z"])


class ClosedSet(Base):
    """Operator Q6 on harmonic-forge#1951: the hook catches three forms only."""

    def test_form_1_iso_with_z_plus_zero_or_a_label(self):
        for text in ("2026-12-15T16:09:52Z", "2026-12-15 16:09 Z", "2026-12-15T16:09:52.5+00:00",
                     "2026-12-15 16:09:52 UTC", "2026-12-15 16:09 GMT"):
            with self.subTest(text=text):
                self.assertEqual([m for m, _ in self.found(f"at {text} today")], [text])

    def test_form_2_hhmm_or_hhmmss_then_z(self):
        self.assertEqual([m for m, _ in self.found("at 16:09Z")], ["16:09Z"])
        self.assertEqual([m for m, _ in self.found("at 16:09:52Z")], ["16:09:52Z"])

    def test_form_3_time_then_label(self):
        for text in ("16:09 UTC", "4 PM GMT", "4:09 PM UTC", "4:09pm UTC"):
            with self.subTest(text=text):
                self.assertEqual([m for m, _ in self.found(f"ends {text} sharp")], [text])

    def test_an_am_pm_label_time_is_read_on_the_twelve_hour_clock(self):
        self.assertEqual(self.found("ends 4:09 PM UTC"), [("4:09 PM UTC", "8:09 AM PST (16:09Z)")])

    def test_forms_outside_the_set_are_allowed(self):
        for text in ("ends UTC 16:09", "ends GMT 4:09", "ends 16:09 (UTC)",
                     "ends 2026-12-15 16:09:52 (UTC)", "Date: Tue Dec 15 16:09:52 2026 +0000",
                     "at 2026-12-15T16:09:52+0000", "ends 16:09 UTC+0", "ends 16:09z"):
            with self.subTest(text=text):
                self.assertEqual(self.found(text), [])
                self.assertEqual(self.decide(text)[0], "allow")


class AllowBiasedStripper(Base):
    """Sticky-wicket reforge step 2 (pass 2 #2-#4): code is read biased to allow."""

    def test_a_list_nested_fence_is_code(self):
        text = "- step:\n  - run:\n    ```\n    expires 16:09Z\n    ```\nDone."
        self.assertEqual(self.found(text), [])

    def test_a_ten_dot_list_fence_is_code(self):
        self.assertEqual(self.found("10. Log:\n   ```\n   started 16:09Z\n   ```"), [])

    def test_a_four_space_indented_line_is_code(self):
        self.assertEqual(self.found("Output:\n\n    started 16:09Z\n"), [])
        self.assertEqual(self.found("Output:\n\n\tstarted 16:09Z\n"), [])

    def test_a_nested_blockquote_fence_is_code_and_closes(self):
        self.assertEqual(self.found("> > ```\n> > started 16:09Z\n> > ```"), [])
        text = "> > ~~~\n> > code\n>>~~~\n\nExpires at 16:09Z."
        self.assertEqual([m for m, _ in self.found(text)], ["16:09Z"])

    def test_an_unclosed_fence_blanks_to_the_end_of_the_reply(self):
        self.assertEqual(self.found("Log:\n```\nstarted 16:09Z\n\nlater 2026-12-15T18:00:00Z"), [])

    def test_a_fence_opened_on_a_list_items_first_line_is_code(self):
        """Preclose reforge pass 1 #7: `- ```` and `1. ```` open a fence, and it closes."""
        self.assertEqual(self.found("- ```\n  16:09Z\n  ```"), [])
        self.assertEqual(self.found("1. ```\n   started 16:09Z\n   ```"), [])
        self.assertEqual(self.decide("- ```\n  16:09Z\n  ```")[0], "allow")
        text = "* ~~~\n  code\n  ~~~\n\nExpires at 16:09Z."
        self.assertEqual([m for m, _ in self.found(text)], ["16:09Z"])

    def test_a_list_marker_with_no_space_does_not_open_a_fence(self):
        self.assertEqual([m for m, _ in self.found("-```\nExpires at 16:09Z.")], ["16:09Z"])

    def test_a_closing_line_with_an_info_string_does_not_close(self):
        text = "```\na\n```py\nstarted 16:09Z\n"
        self.assertEqual(self.found(text), [])


class Guards(Base):
    def test_a_stop_after_another_hooks_block_is_still_scanned(self):
        """Operator Q1: stop_hook_active is no pass."""
        self.assertEqual(self.decide("until 2026-12-15T16:09:52Z", stop_hook_active=True)[0],
                         "block")

    def test_the_corrected_reply_after_a_block_passes(self):
        reason = self.decide("until 2026-12-15T16:09:52Z")[1]
        local = next(t for t in ("8:09 AM PST", "8:09:52 AM PST") if t in reason)
        self.assertEqual(self.decide(f"until {local} (2026-12-15T16:09:52Z)",
                                     stop_hook_active=True)[0], "allow")

    def test_only_the_final_text_of_the_turn_is_scanned(self):
        path = self.transcript("earlier: 2026-12-15T16:09:52Z", "final: all done")
        self.assertEqual(hook.decide({"transcript_path": path}, now=NOW)[0], "allow")

    def test_a_missing_transcript_allows(self):
        self.assertEqual(hook.decide({}, now=NOW)[0], "allow")
        self.assertEqual(hook.decide({"transcript_path": "/nonexistent/t.jsonl"}, now=NOW)[0],
                         "allow")

    def test_main_prints_a_block_decision_and_fails_open_on_bad_input(self):
        payload = json.dumps({"transcript_path": self.transcript("until 2026-12-15T16:09:52Z")})
        with mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(hook.main(), 0)
        self.assertEqual(json.loads(out.getvalue())["decision"], "block")
        with mock.patch.object(sys, "stdin", io.StringIO("not json")), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(hook.main(), 0)
        self.assertEqual(out.getvalue(), "")


class ReforgePassTwoFixes(Base):
    """Reforge epoch pass 2 (sticky-wicket PATCH, harmonic-forge#1951 issuecomment-7746850892)."""

    def test_a_dateless_time_is_rendered_without_a_day(self):
        """#2: at 10:00Z, 22:30Z is never placed on a day (it was Dec 14)."""
        self.assertEqual(self.found("expires at 22:30Z."), [("22:30Z", "2:30 PM PST (22:30Z)")])
        self.assertEqual(self.found("expires at 2026-12-14T22:30Z."),
                         [("2026-12-14T22:30Z", "Mon Dec 14 2:30 PM PST (22:30Z)")])

    def test_an_inline_triple_backtick_span_is_not_a_fence(self):
        """#5: a backtick opener with a backtick later on the line is inline code."""
        text = ("- ```py``` opens a Python block.\n"
                "- The FORCE grant for F1951 expires 2026-12-15T16:09:52Z.\n")
        self.assertEqual(self.decide(text)[0], "block")
        self.assertEqual(self.decide("```py\n16:09Z\n```\n")[0], "allow")

    def test_a_utc_time_inside_a_wrapped_span_is_refused(self):
        """Q13: a span that wraps a line is read as text, so its UTC time blocks
        (fails loud); a one-line span stays code."""
        self.assertEqual(self.decide("Run `sleep\n16:09Z` now.\n")[0], "block")
        self.assertEqual(self.decide("Run `sleep 16:09Z` now.\n")[0], "allow")


class Wiring(unittest.TestCase):
    def _stop_commands(self, data: dict) -> list[str]:
        return [h["command"] for group in data["hooks"]["Stop"] for h in group["hooks"]]

    def test_the_lane_hook_set_wires_the_hook_on_stop(self):
        data = json.loads((REPO / "tools" / "lane" / "lane_hooks.json").read_text())
        self.assertTrue(any("tools/hooks/require_local_times.py" in c
                            for c in self._stop_commands(data)))

    def test_the_repo_settings_wire_the_hook_on_stop(self):
        data = json.loads((REPO / ".claude" / "settings.json").read_text())
        self.assertTrue(any("tools/hooks/require_local_times.py" in c
                            for c in self._stop_commands(data)))


if __name__ == "__main__":
    unittest.main()
