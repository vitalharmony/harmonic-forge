"""Platform hooks every onboarded checkout's lane sessions must run
(harmonic-forge#918). Its own module: `forge_onboard.py` is far past R-0006's cap.

Since harmonic-forge#1307 the requirement is checked over the Forge lane hook
set (`tools/lane/lane_hooks.json`, passed at every Claude lane launch) plus the
project's own settings.json, so the set meets it for every project; a project
need not register these itself.

Each requirement is `(script, event, tools)`. `tools` is the set of tool names
the registration's matcher must cover -- tested as the regex Claude Code treats
the matcher as, never as a substring (`NotebookEdit` contains `Edit` and covers
nothing the guard acts on) -- or `None` for an event with no matcher (a
`UserPromptSubmit` hook). The union over every block naming the script counts, so
one block per tool is as good as one alternation.
"""
from __future__ import annotations

import re

GUARDED_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")
REQUIRED_HOOKS: tuple[tuple[str, str, tuple[str, ...] | None], ...] = (
    ("require_ci_plan.py", "PreToolUse", GUARDED_TOOLS),
    # The deny message tells the lane the operator can type `ALLOW EDIT`; with
    # the guard registered and this not, nothing would ever record the grant.
    ("grant_ci_plan_override.py", "UserPromptSubmit", None),
)

# Every protection that applies to a lane (harmonic-forge#2216), in the shape of
# REQUIRED_HOOKS above: every PreToolUse hook of the core lane set, and the two
# hooks on other events that those rely on. The core set itself must wire each
# one: a copy in one repo's settings covers no other repo.
_EDITS = ("Edit", "Write")
_ALL_EDITS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
_SCHEDULERS = ("Monitor", "CronCreate", "ScheduleWakeup", "RemoteTrigger")
LANE_PROTECTIONS: tuple[tuple[str, str, tuple[str, ...] | None], ...] = (
    *((script, "PreToolUse", ("Bash",)) for script in (
        "batch_gate.py", "block_blind_repeat.py", "block_closing_keywords.py",
        "block_data_migration_close.py", "block_gate_and_write_same_command.py",
        "block_inline_prose.py", "block_irreversible_ops.py", "block_lane2_status_claims.py",
        "block_missing_preclose_inspection.py", "block_raw_board_scan.py",
        "block_route_tightened_merge.py", "block_stale_script_execution.py",
        "block_unbounded_poll.py", "block_undetermined_phase_close.py",
        "deny_foreground_slot.py", "deny_lane3_ae_self_post.py",
        "enforce_gate_ci_on_raw_post.py", "lane3_cloud_cli_policy.py", "mypy_cwd_trap.py",
        "precheck_gate.py", "precheck_lint.py")),
    ("block_lane1_status_claims.py", "PreToolUse", ("Bash", *_EDITS)),
    ("model_tier_gate.py", "PreToolUse", ("Bash", *_EDITS)),
    ("compaction_reload_probe.py", "PreToolUse", ("Bash", "Read")),
    ("precheck_store_guard.py", "PreToolUse", ("Bash", *_ALL_EDITS)),
    ("worktree_busy_guard.py", "PreToolUse", ("Bash", *_ALL_EDITS)),
    ("auto_ae_toggle.py", "PreToolUse", ("Bash", *_ALL_EDITS, *_SCHEDULERS)),
    ("deny_cross_session_contact.py", "PreToolUse", ("SendMessage",)),
    ("tasklist_hold.py", "PreToolUse", ("TaskCreate", "TaskUpdate")),
    REQUIRED_HOOKS[0],  # require_ci_plan
    ("batch_consume.py", "PostToolUse", ("Bash",)),
    ("auto_ae_toggle.py", "UserPromptSubmit", None),
)
# The protections the core set leaves out, each with its reason.
NOT_IN_THE_LANE_SET: dict[str, str] = {
    "deny_advisory_subagent_gh_writes.py": "wired in the advisory agents' own files",
    "gate_codex_tool.py": "Codex only",
    "lane3_codex_write_guard.py": "Codex only",
    "enforce_belt_arming.py": "in the operator overlay",
    "deny_retired_belt_sweep.py": "in the operator overlay",
    "gate_feedback_memory_write.py": "in the operator overlay",
    "afk_defer.py": "afk mode belongs to the session the operator types in, so its repo's settings wire it",
    "block_unchecked_push.py": "the pre-push hook refuses the same push in every checkout that has it",
    "guard_gh_rest_budget.py": "harmonic-forge's settings only; elsewhere the gh shim refuses the scans, "
                               "and nothing refuses a self-made scan override",
}


def _covers(matcher: object, tool: str) -> bool:
    if matcher in (None, "", "*"):
        return True
    try:
        return re.fullmatch(str(matcher), tool) is not None
    except re.error:
        return False


def _names(command: str, script: str) -> bool:
    """`command` runs `script` itself, not a script whose name ends with it."""
    return re.search(rf"(?<!\w){re.escape(script)}", command) is not None


def required_hook_gaps(hooks: dict, required: tuple = REQUIRED_HOOKS) -> list[str]:
    """Each requirement `hooks` does not satisfy, as a readable string."""
    gaps: list[str] = []
    for script, event, tools in required:
        blocks = hooks.get(event) if isinstance(hooks.get(event), list) else []
        named = [b for b in blocks if isinstance(b, dict)
                 and any(isinstance(h, dict) and _names(str(h.get("command", "")), script)
                         for h in b.get("hooks") or [])]
        if not named:
            gaps.append(f"{script} (not registered under {event})")
            continue
        uncovered = [t for t in tools or () if not any(_covers(b.get("matcher"), t)
                                                       for b in named)]
        if uncovered:
            gaps.append(f"{script} (under {event}, matcher does not cover "
                        + ", ".join(uncovered) + ")")
    return gaps
