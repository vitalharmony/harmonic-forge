#!/usr/bin/env python3
"""Checks 8 and 9 of the memory lint: when a lesson is due to become a rule.

Learning's side of `memory_lint.py`, which runs these only while learning is on
(harmonic-forge#2158). The feedback write gate and memory triage read the same
names from here. The storage checks stay in `memory_lint.py`.
"""
from __future__ import annotations

import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from memory_lint import _corpus, _parse_frontmatter, field, memory_files  # noqa: E402

# ---------------------------------------------------------------------------
# Check 8 — lesson aging and promotion (harmonic-forge#500)
# ---------------------------------------------------------------------------

#: A `feedback_*` memory reaching either threshold must be promoted to a rule
#: or hook and shrunk to a pointer (harmonic-forge#493's policy).
PROMOTION_INSTANCES = 2
PROMOTION_AGE_DAYS = 14

#: A memory carrying `promoted:` is a pointer to the rule that now holds the
#: lesson, not the incident log it replaced. The size cap is what makes the
#: promotion real rather than nominal -- a 2 KB "pointer" is the original file
#: with a header bolted on, and it still costs its full weight in every
#: session that loads the store.
MAX_PROMOTED_BYTES = 600

_ALLOW_UNPROMOTED = Path(__file__).resolve().parent / "allow_unpromoted.toml"


def _allow_unpromoted() -> dict[str, str]:
    """`{filename: reason}` for files exempted from the promotion rule.

    Hand-maintained and deliberately not auto-populated: an exemption with no
    stated reason is indistinguishable from an oversight, which is the state
    this whole check exists to end. Parsed with a two-line reader rather than
    tomllib so the file's shape stays obvious to a human editing it under
    time pressure.
    """
    if not _ALLOW_UNPROMOTED.is_file():
        return {}
    allowed: dict[str, str] = {}
    for line in _ALLOW_UNPROMOTED.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        allowed[key.strip().strip('"')] = value.strip().strip('"')
    return allowed


_GATE_KEYS = ("type", "rule_check")
RULE_CHECK_FORM = re.compile(r"^(?:R-\d{4}|none\s*\(\s*searched:\s*[^)\s][^)]*\))$", re.IGNORECASE)


class GateFrontmatter:
    """The two fields the #981 gate decides on, read by a strict grammar.

    Reforged twice (sticky-wicket, harmonic-forge#981): regex readers let
    through every form they did not recognize, and a scope-blind reader read a
    nested key as the gate's. Frontmatter is now accepted only in the two-level
    `key: value` shape every memory in the store already uses (verified against
    all 367 on 2026-10-13): a top-level `key:` or `key: value` line, or a
    two-space-indented `key: value` under a top-level `key:` with no value.
    Anything else (a quoted key, a list item, deeper indentation, a block
    scalar, unclosed frontmatter) is an error, and so is a key seen twice in
    the same scope.

    `type` is read at the top level or directly under `metadata:`, with an
    inline ` #` comment and surrounding quotes stripped. `rule_check` is read at
    the top level, verbatim but for surrounding quotes, and must be
    `R-NNNN` or `none (searched: <terms>)`.

    A `rule_check` directly under `metadata:` is read too, under the same
    form, into `at_rest_rule_check` / `at_rest_errors` only
    (harmonic-forge#1284). The harness relocates the key there during a memory
    Write, so a file at rest carries it nested although the hook saw it at the
    top level. The hook reads `rule_check` and `errors`, never these two, so
    its decision is unchanged; Check 9, which reads the store at rest, accepts
    them.
    """

    _TOP = re.compile(r"^([A-Za-z_]+):(?: (.*))?$")
    _CHILD = re.compile(r"^  ([A-Za-z_]+):(?: (.*))?$")

    def __init__(self, text: str) -> None:
        self.values: dict[str, str] = {}
        self.errors: list[str] = []
        #: harmonic-forge#1284: form errors of a `rule_check` nested under
        #: `metadata:`. Never merged into `errors`, which the hook denies on.
        self.at_rest_errors: list[str] = []
        self.has_frontmatter = False
        self.frontmatter_lines = 0
        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            return
        body: list[str] = []
        for line in lines[1:]:
            if line.strip() == "---":
                self.has_frontmatter = True
                break
            body.append(line)
        if not self.has_frontmatter:
            self.errors.append("frontmatter opened with `---` is never closed")
            return
        self.frontmatter_lines = len(body) + 2
        seen: set[tuple[str, str]] = set()
        parent: str | None = None
        for line in body:
            if not line.strip():
                continue
            top, child = self._TOP.match(line), self._CHILD.match(line)
            if top:
                key, raw = top.group(1), (top.group(2) or "").strip()
                parent = key if not raw else None
                scope = ""
            elif child and parent is not None:
                key, raw = child.group(1), (child.group(2) or "").strip()
                scope = parent
            else:
                self.errors.append(f"frontmatter line {line.strip()[:40]!r} is outside the `key: value` grammar")
                continue
            if (scope, key) in seen:
                self.errors.append(f"`{key}:` appears more than once")
                continue
            seen.add((scope, key))
            if key == "type" and scope in ("", "metadata"):
                value = re.sub(r"\s+#.*$", "", raw).strip().strip("\"'").strip()
                if not value or value.startswith("["):
                    self.errors.append(f"`type:` has no single value ({raw!r})")
                elif "type" in self.values:
                    self.errors.append("`type:` appears more than once")
                else:
                    self.values["type"] = value
            elif key == "rule_check" and scope == "":
                value = raw.strip().strip("\"'").strip()
                if not RULE_CHECK_FORM.match(value):
                    self.errors.append(f"`rule_check: {value}` is neither `R-NNNN` nor `none (searched: <terms>)`")
                else:
                    self.values["rule_check"] = value
            elif key == "rule_check" and scope == "metadata":
                value = raw.strip().strip("\"'").strip()
                if not RULE_CHECK_FORM.match(value):
                    self.at_rest_errors.append(
                        f"`rule_check: {value}` is neither `R-NNNN` nor `none (searched: <terms>)`")
                else:
                    self.values["metadata.rule_check"] = value

    @property
    def rule_check(self) -> str | None:
        return self.values.get("rule_check")

    @property
    def at_rest_rule_check(self) -> str | None:
        """The `rule_check` nested under `metadata:` (harmonic-forge#1284).
        Check 9 reads it; the hook never does."""
        return self.values.get("metadata.rule_check")

    @property
    def is_feedback_type(self) -> bool:
        return self.values.get("type", "").lower() == "feedback"


def may_be_feedback(name: str, text: str) -> bool:
    """Whether the gate's strict grammar applies to this file (operator ruling,
    harmonic-forge#981, option A: the gate targets good-faith sessions).

    True for a `feedback_*.md` filename, or when the word "feedback" appears
    anywhere in the frontmatter. A non-feedback memory whose valid YAML falls
    outside the strict grammar (a folded description, a list) is then left
    alone (AC3). Known limit, stated rather than chased: YAML escapes or tags
    that spell "feedback" without the literal word are not caught; that is
    deliberate evasion, which this gate does not claim to stop.
    """
    if name.startswith("feedback_") and name.endswith(".md"):
        return True
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    head: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        head.append(line)
    return "feedback" in "\n".join(head).lower()


def is_feedback_memory(name: str, text: str) -> bool:
    """harmonic-forge#981: a `feedback_*.md` filename, or a frontmatter `type`
    of feedback (read by `GateFrontmatter`)."""
    if name.startswith("feedback_") and name.endswith(".md"):
        return True
    return GateFrontmatter(text).is_feedback_type


#: harmonic-forge#981: the feedback memories that predate the `rule_check:` gate.
FEEDBACK_ALLOWLIST = Path(__file__).resolve().parent / "feedback_allowlist.txt"


def _allowlisted() -> set[str]:
    try:
        lines = FEEDBACK_ALLOWLIST.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    return {ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")}


def check_rule_check(store: Path) -> list[str]:
    """Check 9 (report-only, harmonic-forge#981): a feedback memory with no
    `rule_check:` that is not in the committed allowlist.

    `gate_feedback_memory_write.py` refuses such a file at a Write/Edit; this
    catches what that hook cannot see: a Bash or Codex write, a type flipped
    after creation, or a write from a repo that does not wire the hook.
    """
    allowed = _allowlisted()
    findings: list[str] = []
    for f in memory_files(store):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if f.name in allowed:
            continue
        gate = GateFrontmatter(text)
        errors = gate.errors + gate.at_rest_errors
        if errors and may_be_feedback(f.name, text):
            findings.append(f"{f.name}: malformed gate frontmatter: {'; '.join(errors)}")
        elif is_feedback_memory(f.name, text) and not (gate.rule_check or gate.at_rest_rule_check):
            findings.append(f"{f.name}: feedback memory with no `rule_check:` and not in "
                            "feedback_allowlist.txt (written around the #981 gate?)")
    return findings


def check_aging(store: Path, today: date | None = None) -> list[str]:
    """Feedback memories that are due for promotion, or cannot be assessed.

    **The grandfathering is INVERTED relative to how harmonic-forge#494 first
    specified it, and that inversion is the entire point of this check
    existing.** #494 would have reported-only on a missing `first_seen:` and
    gated only files that had it. Measured live on 2026-09-06: **zero** of the
    144 `feedback_*` files carried the field, so every one was grandfathered
    and the check gated on nothing -- the `promoted:` requirement, the
    `allow_unpromoted.toml` hatch and the pointer-size rule were all
    unreachable on delivery. Nothing in the #493 tree ever populated the
    fields either, so it would have stayed inert rather than temporarily so.

    Here, a MISSING field is itself the finding. `backfill_frontmatter.py`
    populates them; after that, a file without them is a new memory written
    without them, which is exactly what should be caught.
    """
    today = today or date.today()
    allowed = _allow_unpromoted()
    _mise, rule_ids, _roots = _corpus()
    findings: list[str] = []

    for f in memory_files(store):
        if not f.name.startswith("feedback"):
            continue
        text = f.read_text(encoding="utf-8")
        fm = _parse_frontmatter(text)

        missing = [k for k in ("first_seen", "instances") if not field(fm, k)]
        if missing:
            findings.append(
                f"{f.name}: missing {', '.join(missing)} — run "
                "`tools/memory/backfill_frontmatter.py --apply`")
            continue

        try:
            instances = int(str(field(fm, "instances")).strip())
        except ValueError:
            findings.append(f"{f.name}: instances: {field(fm, 'instances')!r} is not a number")
            continue
        try:
            first_seen = date.fromisoformat(str(field(fm, "first_seen")).strip())
        except ValueError:
            findings.append(f"{f.name}: first_seen: {field(fm, 'first_seen')!r} is not a date")
            continue

        promoted = field(fm, "promoted").strip()
        if promoted:
            # Checked BEFORE the threshold test: a promoted file is over the
            # threshold by definition (that is why it was promoted), so
            # testing the threshold first would report every promoted file.
            if promoted not in rule_ids and rule_ids:
                findings.append(
                    f"{f.name}: promoted: {promoted} is in neither rule registry")
            size = len(text.encode("utf-8"))
            if size > MAX_PROMOTED_BYTES:
                findings.append(
                    f"{f.name}: carries promoted: {promoted} but is {size} bytes "
                    f"(> {MAX_PROMOTED_BYTES}) — a promoted memory is a pointer, "
                    "shrink it in the same commit that sets the marker")
            continue

        age = (today - first_seen).days
        over = []
        if instances >= PROMOTION_INSTANCES:
            over.append(f"instances={instances}")
        if age >= PROMOTION_AGE_DAYS:
            over.append(f"{age}d old")
        # `allowed.get(...)` not `in allowed`: an entry with an EMPTY reason
        # must not exempt. F500 requires a non-empty reason, and the file's
        # own header says why -- an exemption with no stated reason is
        # indistinguishable from an oversight, which is the state this check
        # exists to end. Caught by its own test; the first implementation
        # checked membership alone and silently honoured `file = ""`.
        if over and not allowed.get(f.name, "").strip():
            findings.append(
                f"{f.name}: {' and '.join(over)} — needs `promoted: R-NNNN` or "
                "an entry in tools/memory/allow_unpromoted.toml with a reason")
    return findings
