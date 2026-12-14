#!/usr/bin/env python3
"""Mechanical assertions over SKILL.md and DESIGN.md (harmonic-forge#518 AC2,
AC10; harmonic-forge#659).

harmonic-forge#659 moved the skill's former body, verbatim bar the Lane 3 sweep
retirement, to `DESIGN.md`, and cut `SKILL.md` to "run belt_plan.py, make exactly
the calls it prints". The rationale assertions below therefore read `DESIGN`;
`TestSkillIsTheShortProcedure` asserts the new `SKILL.md` itself.

AC2 exists because the defect it targets survived a human reading past it: the
Documents file's Lane 2 section ends "My role in this loop is limited to **Lane
1** review, handoff, and AE-and-sweep work," and also grants merge-and-close.
A reviewer read that and did not see it.

**Why this is not a substring search.** The Lane 2 section legitimately names
`ae-and-sweep` — in its list of marker kinds the belt stays *silent* on, which
is the opposite of claiming the authority. A naive `"ae-and-sweep" in lane2`
check fails on correct text, and the predictable response to a test that cries
wolf is to weaken it until it means nothing. So the enumeration of marker kinds
is excluded, and what is asserted is an authority *grant*.
"""

import re
import sys
import unittest
from pathlib import Path

SKILL = Path(__file__).parent / "SKILL.md"
DESIGN = Path(__file__).parent / "DESIGN.md"

#: The kinds enumeration — marker names as data, not as authority. Anything on
#: this line is a `kind=` value the belt filters on.
_KINDS_LINE = re.compile(
    r"^Fires on .*?\.\s*Silent on .*?$|^channel\.$", re.MULTILINE | re.DOTALL
)

#: Verbs that would grant Lane 2 something only Lane 1 may do.
_AUTHORITY = (
    "merge and close",
    "merge the pr",
    "close the issue",
    "may merge",
    "may close",
    "post an ae",
    "post a sweep",
    "ae-and-sweep work",
    "lane 1 review, handoff",
)


def _norm(text: str) -> str:
    """Lowercase, drop markdown emphasis, collapse whitespace.

    Asserting exact substrings against hard-wrapped prose is brittle in a way
    that fails *open*: `merge and\\nclose directly` does not contain "merge and
    close directly", so a naive check would report the authority absent from
    Lane 1 — and would equally miss it if it appeared in Lane 2. Both directions
    matter, so normalize before matching.
    """
    # `*` only. Stripping `_` as emphasis destroys identifiers —
    # `assert_identity` becomes `assertidentity` and `Harmonic_Projects`
    # becomes `harmonicprojects`, so assertions about code names silently stop
    # matching. This document uses `*` for emphasis throughout.
    return re.sub(r"\s+", " ", text.replace("*", "")).lower()


def _section(name: str) -> str:
    text = DESIGN.read_text(encoding="utf-8")
    start = text.index(f"## Role: {name}")
    rest = text[start + 1:]
    nxt = rest.find("\n## ")
    return rest[:nxt] if nxt != -1 else rest


def _prose_only(section: str) -> str:
    """Section text with the marker-kind enumeration removed."""
    out = []
    for line in section.splitlines():
        low = line.lower()
        if low.startswith("fires on ") or low.startswith("sweep`, `ae-and-sweep"):
            continue
        if "silent on" in low or low.strip() == "channel.":
            continue
        out.append(line)
    return "\n".join(out)


class TestLane2CarriesNoLane1Authority(unittest.TestCase):
    """AC2. Asserted rather than reviewed, because review already failed once."""

    def test_no_authority_grant_in_the_lane_2_section(self):
        prose = _norm(_prose_only(_section("Lane 2")))
        for phrase in _AUTHORITY:
            self.assertNotIn(phrase, prose, f"Lane 2 must not be granted: {phrase!r}")

    def test_the_lane_2_section_states_its_prohibitions_positively(self):
        """Absence of a grant is not the same as a stated boundary. The
        Documents file had no explicit prohibition either, which is part of how
        the wrong text went unnoticed."""
        prose = _norm(_section("Lane 2"))
        for required in ("does not push", "merge", "close", "file issues"):
            self.assertIn(required, prose)
        self.assertIn("r-0157", prose)

    def test_merge_and_close_is_granted_to_lane_1_only(self):
        """The authority exists; it belongs in exactly one section."""
        self.assertIn("merge and close directly", _norm(_section("Lane 1")))
        self.assertNotIn("merge and close directly", _norm(_prose_only(_section("Lane 2"))))
        self.assertNotIn("merge and close directly", _norm(_prose_only(_section("Lane 3"))))


class TestEveryRoleHasTheOwnOutputPredicate(unittest.TestCase):
    """AC10 — the check orthogonal to the other two, per role."""

    def test_the_shared_section_states_it(self):
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("never answered", text)
        self.assertIn("my own posted markers", text)

    def test_it_is_named_as_the_orthogonal_one(self):
        """Stating the check is not enough — the reason it exists is what stops
        it being dropped as redundant with the other two."""
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("orthogonal", text)
        self.assertIn("hrse#1715", text)


class TestRefusalIsStatedBeforeArming(unittest.TestCase):
    """The settled decision: no lane means no protocols, neither one."""

    def test_no_lane_fallback_to_lane_1(self):
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("do not fall back to lane 1", text)

    def test_identity_is_asserted_before_polling(self):
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("assert_identity", text)
        self.assertIn("refuse rather than return empty", text)


class TestNoBareGh(unittest.TestCase):
    """AC4/TC4 — every documented invocation is wrapped."""

    def test_every_gh_invocation_in_the_skill_is_scoped(self):
        for i, line in enumerate(DESIGN.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if re.search(r"(?<![-\w])gh\s+(api|search|issue|pr|repo)\b", stripped):
                self.assertIn("gh-as", stripped, f"line {i}: bare gh — {stripped!r}")

    def test_gh_auth_switch_appears_nowhere(self):
        """R-0014. It mutates global state for every other session on the box."""
        self.assertNotIn("gh auth switch", DESIGN.read_text(encoding="utf-8"))


class TestRunnableBeltCommandPerLane(unittest.TestCase):
    """harmonic-forge#570 AC1/AC2/AC7 -- a literal, runnable, unambiguous-path
    command per lane, not a description of one."""

    def test_every_path_reference_is_unambiguous(self):
        """A bare `tools/gh/...` reads as skill-relative from this file's
        real location two directories below the repo root, and resolves to
        nothing there -- every mention must be absolute or explicitly
        repo-root-relative, INCLUDING inside fenced code blocks (a runnable
        command is exactly where AC2's own regression would land -- a
        backtick-only scan misses every command in a ``` fence)."""
        text = DESIGN.read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            idx = line.find("tools/gh/")
            while idx != -1:
                prefix = line[:idx]
                if not (prefix.endswith("~/harmonic-forge/") or prefix.endswith("harmonic-forge/")):
                    self.fail(f"line {i}: ambiguous 'tools/gh/' reference: {line!r}")
                idx = line.find("tools/gh/", idx + 1)

    def test_lane_1_belt_is_worktrees_first_not_a_repo_wide_sweep(self):
        """harmonic-forge#590 inverted this: the repo-wide `--queue-for l1`
        sweep is the SUSPENDERS' backstop, and arming it as Lane 1's belt was
        the regression. This test used to assert the opposite -- it has been
        red since #590 merged, which is exactly how a vacuous guard in the
        sibling suite survived review (#594 preclose finding)."""
        text = DESIGN.read_text(encoding="utf-8")
        lane1 = text.split("- **Lane 1**", 1)[1].split("- **Lane 2**", 1)[0]
        self.assertIn("--all-worktrees", lane1)
        # #618 split the flags: the forbidden thing is the UNBOUNDED sweep.
        # `--queue-for l1` is Lane 1's bounded inbound queue and belongs here.
        self.assertNotIn("--sweep-for", lane1)
        self.assertIn("--queue-for l1", lane1)

    #: The block harmonic-forge#607 rewrote. Scoped, not a whole-file search:
    #: the first version of these guards passed with two of the three filter
    #: rows deleted, because `QUEUE_KINDS` and `discussion` already appeared
    #: elsewhere in the file (#607 preclose finding).
    def _filter_block(self) -> str:
        text = DESIGN.read_text(encoding="utf-8")
        start = text.index("**The lane belts are a different mechanism")
        end = text.index("**This rule is only total if Lane 1 posts")
        return text[start:end]

    def test_the_filter_block_names_every_filter_the_code_applies(self):
        """Doc-SYNC, not doc-only: imports the module and compares. Renaming
        or deleting `_is_l2_finding` in the code must fail this, which the
        first version of this guard did not do -- it never read the code, so
        the AC's "while `_is_l2_finding` exists" condition was unevaluated."""
        sys.path.insert(0, str(DESIGN.parent.parent.parent / "tools" / "gh"))
        sys.path.insert(0, str(DESIGN.parent.parent.parent / "tools" / "onboard"))
        import watch_lane_posts
        self.assertTrue(hasattr(watch_lane_posts, "_is_l2_finding"),
                        "the doc documents a filter the code no longer has")
        for lane, kinds in watch_lane_posts.QUEUE_KINDS.items():
            if "discussion" in kinds:
                self.fail("`discussion` is queue-eligible again; the doc says "
                          "it was removed and measured")
        # Assert the TABLE ROWS, not the tokens. #607's first guard checked
        # whether each name appeared anywhere in the block -- and every one of
        # them also appears in the block's own prose, so deleting two of the
        # three rows shipped green. Measured, before this fix:
        #   delete `QUEUE_KINDS[lane]` row  -> 0 failures
        #   delete `_is_l2_finding` row     -> 0 failures
        rows = [line for line in self._filter_block().splitlines()
                if line.startswith("| `")]
        self.assertEqual(len(rows), 3, f"expected three filter rows, got {rows!r}")
        subjects = [line.split("`")[1] for line in rows]
        self.assertEqual(subjects, ["QUEUE_KINDS[lane]", "_is_l2_finding", "discussion"],
                         f"a filter row was removed or reordered: {subjects!r}")

    def test_the_block_does_not_claim_the_belts_have_no_filters(self):
        """harmonic-forge#607. The retired claim, scoped to the block that
        describes the belts -- the identical sentence is CORRECT of
        `discover_l1_sweep` and stays there."""
        for claim in ("no precedence table", "no exclusion list"):
            self.assertNotIn(claim, self._filter_block())

    def test_the_sweep_keeps_the_claim_that_is_true_of_it(self):
        """The retired sweep really did filter nothing -- executed:
        `[handoff, L2 Finding]` put the issue IN the sweep. Deleting this
        sentence would lose a true statement, which #607's first attempt did.
        harmonic-forge#766 deleted the `discover_l1_sweep` function itself and
        its spelled name from this doc, so this no longer checks for the name
        -- only the substantive claim."""
        text = DESIGN.read_text(encoding="utf-8")
        self.assertIn("no precedence table, no exclusion list", text)
        self.assertNotIn("discover_l1_sweep", text)

    def test_each_filter_row_cites_its_incident(self):
        """A filter with no recorded reason reads as accretion, and this repo
        deletes accretion. Scoped so deleting any one row fails."""
        block = self._filter_block()
        self.assertIn("580", block, "the finding exclusion must cite #580")
        self.assertIn("63 issues", block, "the discussion removal must cite its measurement")

    def test_no_armed_command_anywhere_arms_lane1s_repo_wide_sweep(self):
        """harmonic-forge#640 preclose finding 1: scoping this to one section
        left every heading before it unchecked -- the exact retired command
        re-armed immediately above `## The suspenders` passed the old,
        narrower version of this guard green. Checked FILE-WIDE: the operator
        ruled the unbounded sweep out for Lane 1 entirely, not out of one
        section."""
        text = DESIGN.read_text(encoding="utf-8")
        armed = [line for line in text.splitlines()
                 if "watch_lane_posts.py" in line and "--sweep-for l1" in line]
        self.assertFalse(armed,
                         "the repo-wide sweep is retired for Lane 1; no command "
                         f"arming it should remain anywhere in SKILL.md, found: {armed!r}")

    def test_lane_2_belt_is_worktrees_first(self):
        """harmonic-forge#596: naming the shared lane-2 checkout resolved 0/1 in
        the detached-HEAD resting state, and Lane 2 is required to work in
        `/tmp/<repo>-<issue>-impl` anyway -- the one path a static list can
        name is the one path it may not work in."""
        text = DESIGN.read_text(encoding="utf-8")
        lane2 = text.split("- **Lane 2**", 1)[1].split("- **Lane 3**", 1)[0]
        self.assertIn("--all-worktrees", lane2)
        self.assertNotIn("--worktrees ~/", lane2)
        # And queue discovery, which worktrees-only silently removed: Lane 2's
        # inbound handoff has no worktree by construction (#596 preclose).
        self.assertIn("--queue-for l2", lane2)

    def test_lane_3_belt_derives_its_repo_set(self):
        """harmonic-forge#596: a belt scanning a subset is a partial belt and
        looks exactly like a whole one -- and per R-0122 the set is derived
        from the manifest, not listed here."""
        text = DESIGN.read_text(encoding="utf-8")
        lane3 = text.split("- **Lane 3**", 1)[1].split("**A monitor that never", 1)[0]
        self.assertIn("--account-repos", lane3)
        self.assertNotIn("--repo vitalharmony/", lane3)

    def test_states_the_belt_is_watch_lane_posts_and_rebuilding_is_the_defect(self):
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("`watch_lane_posts.py` already is the belt", text)
        self.assertIn("that re-derivation is the defect", text)

    def test_names_cron_and_hand_written_poller_as_neither_mechanism(self):
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("`croncreate` and a hand-written poller script are neither", text)

    def test_states_the_zero_resolved_reporting_guarantee(self):
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("never silently, when zero resolved", text)


class TestSkillIsTheShortProcedure(unittest.TestCase):
    """harmonic-forge#659 AC4. A 493-line skill was paraphrased instead of
    copied; the skill is now a procedure whose only content is "run the plan,
    copy it exactly"."""

    def _text(self) -> str:
        return SKILL.read_text(encoding="utf-8")

    def test_skill_is_at_most_32_lines(self):
        # harmonic-forge#1891: raised from 30 to 32 for AC3's two new rows
        # (operator Q2, 2026-12-12).
        self.assertLessEqual(len(self._text().splitlines()), 32)

    def test_skill_runs_belt_plan(self):
        self.assertIn("python3 ~/harmonic-forge/tools/lane/belt_plan.py", self._text())

    def test_skill_says_copy_exactly(self):
        self.assertIn("character for character", _norm(self._text()))

    def test_skill_names_what_to_report(self):
        text = _norm(self._text())
        self.assertIn("monitor task id", text)
        self.assertIn("loop job id", text)

    def test_skill_never_stops_and_never_asks(self):
        text = _norm(self._text())
        self.assertIn("never stops", text)
        self.assertIn("never asks the operator", text)

    def test_skill_does_not_send_lanes_to_design_md(self):
        """AC4: the rationale lives beside the skill, and the skill does not
        tell lanes to read it -- reading prose is what produced paraphrase."""
        self.assertNotIn("DESIGN.md", self._text())

    def test_skill_carries_no_runnable_command_of_its_own(self):
        """Any command retyped here is a second source that can drift from
        belt_plan.py -- the class #651 and #659 exist to remove."""
        text = self._text()
        self.assertNotIn("watch_lane_posts.py", text)
        self.assertNotIn("--sweep-for", text)
        self.assertNotIn("/loop 10m", text)

    def test_frontmatter_is_unchanged(self):
        text = self._text()
        self.assertTrue(text.startswith("---\nname: belt-and-suspenders\n"))
        self.assertIn("description: Arm a lane's proactive work-discovery protocol", text)


class TestPacingBackOffIsScheduleWakeup(unittest.TestCase):
    """harmonic-forge#659 preclose F: DESIGN.md said to back off the loop toward
    3600s while the hook denies any /loop or CronCreate but the canonical 10m
    one. Arming is fixed; back-off is ScheduleWakeup."""

    def test_skill_says_back_off_uses_schedule_wakeup(self):
        lines = [line for line in SKILL.read_text(encoding="utf-8").splitlines()
                 if "ScheduleWakeup" in line]
        self.assertTrue(lines, "SKILL.md must name ScheduleWakeup as the back-off")
        self.assertIn("back-off", _norm(" ".join(lines)))

    def test_design_says_arming_is_fixed_and_back_off_is_schedule_wakeup(self):
        text = _norm(DESIGN.read_text(encoding="utf-8"))
        self.assertIn("arming is fixed at 30m", text)
        self.assertIn("back off with `schedulewakeup`", text)
        self.assertNotIn("back off toward `schedulewakeup`'s", text)


class TestDesignRetiresTheLane3Sweep(unittest.TestCase):
    """harmonic-forge#659 AC1: no doc shows `--sweep-for l3` as a runnable
    command."""

    def test_no_runnable_sweep_for_l3_in_design(self):
        armed = [line for line in DESIGN.read_text(encoding="utf-8").splitlines()
                 if "watch_lane_posts.py" in line and "--sweep-for" in line]
        self.assertFalse(armed, f"a runnable sweep command remains: {armed!r}")


class TestTickOutputSilence(unittest.TestCase):
    """harmonic-forge#749: rules 6-8 are pinned so a later edit cannot drop them silently."""

    def test_silence_rules_are_present(self):
        text = SKILL.read_text(encoding="utf-8")
        for phrase in (
            "## Tick output — silence is the default",
            "**Nothing is owed to this lane → the final message is exactly `·`.**",
            "A loop tick calls `ScheduleWakeup` with `noop: true` first and writes `·` after its result",
            "**A no-op writes no text other than `·` and makes no tool call the rules do not require**",
            "Claude Code re-prompts a turn that ends with no text, so `·` is that floor, not a report.",
            "**Another lane's event is not this lane's news.**",
            "**Speak only when this lane acted, or needs the operator.**",
            "Never relay, restate, or announce another lane's post to the operator.",
        ):
            self.assertIn(phrase, text)
        # harmonic-forge#1418: an ending with no text is re-prompted by Claude
        # Code, so the old no-text endings must not survive anywhere in the skill.
        for stale in ("simply end the turn", "no text at all"):
            self.assertNotIn(stale, text)

    def test_tick_commands_run_as_separate_calls(self):
        """harmonic-forge#1929 AC3: step 5 runs each tick command as its own call."""
        self.assertIn("Each tick command runs as its own Bash call, in the order printed, "
                      "and a failure in one does not skip the rest (harmonic-forge#1929).",
                      SKILL.read_text(encoding="utf-8"))



class TestPluginMonitorFallback(unittest.TestCase):
    """harmonic-forge#1746: served-ness is `belt_plan.py`'s `plugin_monitor`,
    read from the live supervisor's claim. `TaskList` never lists a plugin
    monitor, so the skill no longer consults it for that decision, and every
    re-arm takes the harness fallback."""

    def test_plugin_monitor_alone_decides_the_monitor_call(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("**Make the `Monitor` call unless it also prints `plugin_monitor`**", text)
        self.assertNotIn("Run `TaskList` first", text)
        self.assertNotIn("from `TaskList`", text)

    def test_every_rearm_takes_the_fallback(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("runs `belt_plan.py --fallback` with the same arguments", text)

    def test_the_heartbeat_is_the_printed_command(self):
        """Sticky-wicket PATCH (issuecomment-7426011539): the skill runs
        `belt_plan.py`'s `heartbeat` field as given, never a `--scope` it
        derives from display text or a typed `--repo`."""
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("run the `heartbeat` command `belt_plan.py` printed, exactly as given", text)
        self.assertNotIn("--scope <owner/repo>", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
