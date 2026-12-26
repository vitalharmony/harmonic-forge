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

# The 21 hooks the operator approved as protections (harmonic-forge#2203, "Levels of
# the hooks"). The core lane set itself must wire each of these, in the shape of
# REQUIRED_HOOKS above: a copy in one repo's settings covers no other repo. Every
# other hook is Standard or Optional there, and is not checked here.
_ALL_EDITS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
LANE_PROTECTIONS: tuple[tuple[str, str, tuple[str, ...] | None], ...] = (
    *((script, "PreToolUse", ("Bash",)) for script in (
        "batch_gate.py", "block_closing_keywords.py", "block_data_migration_close.py",
        "block_gate_and_write_same_command.py", "block_irreversible_ops.py",
        "block_lane2_status_claims.py", "block_missing_preclose_inspection.py",
        "block_route_tightened_merge.py", "block_undetermined_phase_close.py",
        "deny_lane3_ae_self_post.py", "enforce_gate_ci_on_raw_post.py",
        "lane3_cloud_cli_policy.py", "precheck_gate.py")),
    ("block_lane1_status_claims.py", "PreToolUse", ("Bash", "Edit", "Write")),
    ("precheck_store_guard.py", "PreToolUse", ("Bash", *_ALL_EDITS)),
    ("auto_ae_toggle.py", "PreToolUse",
     ("Bash", *_ALL_EDITS, "Monitor", "CronCreate", "ScheduleWakeup", "RemoteTrigger")),
    ("auto_ae_toggle.py", "UserPromptSubmit", None),
    ("deny_cross_session_contact.py", "PreToolUse", ("SendMessage",)),
    ("batch_consume.py", "PostToolUse", ("Bash",)),
)
# The approved protections the lane set leaves out, each with its reason.
NOT_IN_THE_LANE_SET: dict[str, str] = {
    "deny_advisory_subagent_gh_writes.py": "wired in the advisory agents' own files",
    "gate_codex_tool.py": "Codex only",
    "lane3_codex_write_guard.py": "Codex only",
}


def _covers(matcher: object, tool: str) -> bool:
    if matcher in (None, "", "*"):
        return True
    try:
        return re.fullmatch(str(matcher), tool) is not None
    except re.error:
        return False


def required_hook_gaps(hooks: dict, required: tuple = REQUIRED_HOOKS) -> list[str]:
    """Each requirement `hooks` does not satisfy, as a readable string."""
    gaps: list[str] = []
    for script, event, tools in required:
        blocks = hooks.get(event) if isinstance(hooks.get(event), list) else []
        named = [b for b in blocks if isinstance(b, dict)
                 and any(isinstance(h, dict) and script in str(h.get("command", ""))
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
