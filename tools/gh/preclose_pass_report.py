#!/usr/bin/env python3
"""Preclose passes per Tooling Exception issue (harmonic-forge#838 AC6).

Read-only. One row per preclose receipt in ``~/.claude/state/preclose``: how
many passes the issue took, whether the operator forced past the cap, how many
findings survived the last pass, and whether a post-verdict check ran. Run it
once before #838's review-the-handoff change lands and again after ten more
Tooling Exception closes, and compare the passes per issue.

A second table lists every pass that recorded its cost (harmonic-forge#889):
panel tokens, panel wall-clock, and the Codex cross-family check's wall-clock.
Neither figure includes the Lane 1 session's own orchestration cost, which a
lane session cannot read.

    preclose_pass_report.py [--dir PATH] [--since YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import preclose_enrollment  # noqa: E402
import preclose_passes  # noqa: E402


ARCHIVE = Path.home() / ".local/share/harmonic-forge/telemetry/archive"


def archived_passes(root: Path, skipped: list[str] | None = None) -> dict[str, dict[str, dict]]:
    """Every completed pass per issue from the #826 archive of overwritten
    receipts, as `{issue: {head sha: pass entry}}`. The archive stores whole
    receipts, so an archived pass keeps its cost fields (#889 sticky-wicket
    PATCH); a receipt from before #834 has no pass history and contributes its
    reviewed head as a bare entry. Best-effort: an unreadable file is skipped,
    and named in `skipped`."""
    found: dict[str, dict[str, dict]] = {}
    for path in root.glob("**/preclose-receipts/*.jsonl.gz"):
        try:
            lines = gzip.open(path, "rt", encoding="utf-8").read().splitlines()
        except (OSError, EOFError, UnicodeDecodeError):
            if skipped is not None:
                skipped.append(str(path))
            continue
        for line in lines:
            try:
                record = json.loads(line).get("record") or {}
            except (ValueError, AttributeError):
                # A line that will not decode is a record this count misses:
                # say so, never skip silently (F838 post-verdict check).
                if skipped is not None:
                    skipped.append(f"{path}: undecodable line")
                continue
            key = f"{record.get('repo', '?')}#{record.get('issue', '?')}"
            entries = found.setdefault(key, {})
            for entry in preclose_passes.history(record):
                if entry.get("sha"):
                    held = entries.get(entry["sha"])
                    # The richer copy wins whatever the archive's order (#889
                    # post-verdict check): a costed entry over a bare one.
                    if held is None or (preclose_passes.pass_cost_view(held)["panel"] == "unknown"
                                        and preclose_passes.pass_cost_view(entry)["panel"] != "unknown"):
                        entries[entry["sha"]] = entry
            head = preclose_passes.reviewed_head(record)
            if record.get("status") == "complete" and head:
                entries.setdefault(head, {"sha": head})
            if not entries:
                found.pop(key)
    return found


def archived_heads(root: Path, skipped: list[str] | None = None) -> dict[str, set[str]]:
    """Completed heads per issue (kept for its callers): the keys of
    `archived_passes`."""
    return {issue: set(entries) for issue, entries in archived_passes(root, skipped).items()}


def rows(directory: Path, since: datetime | None = None, archive: Path | None = None,
         skipped: list[str] | None = None) -> list[dict]:
    history = archived_passes(archive, skipped) if archive else {}
    out = []
    for path in sorted(directory.glob("*.json")):
        # Only pass receipts: a kill-check receipt (`*.kill.json`) and the
        # experiment flag share the store and are not passes (#890 preclose
        # pass 2, duplicate rows).
        if path.name.endswith(".kill.json") or path.name == preclose_enrollment.EXPERIMENT_FILE:
            continue
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(receipt, dict) or receipt.get("issue") is None:
            continue
        modified = datetime.fromtimestamp(os.stat(path).st_mtime, tz=timezone.utc)
        if since and modified < since:
            continue
        live = preclose_passes.history(receipt)
        current = preclose_passes.current(live)
        issue = f"{receipt.get('repo', '?')}#{receipt.get('issue', '?')}"
        # One merged, SHA-deduplicated pass list feeds both the pass count and
        # the cost rows (#889 sticky-wicket PATCH): the live receipt's entry
        # wins over an archived copy of the same pass.
        live_shas = {p.get("sha") for p in live if p.get("sha")}
        passes = [entry for sha, entry in history.get(issue, {}).items()
                  if sha not in live_shas] + live
        seen = {p.get("sha") for p in passes if p.get("sha")}
        out.append({
            "issue": issue,
            "passes": max(len(current), len(seen)),
            "epochs": len({int(p.get("epoch") or 0) for p in passes}) or 0,
            "forced": len(current) > preclose_passes.MAX_PASSES,
            "surviving_last": int(current[-1].get("surviving") or 0) if current else 0,
            "post_verdict_check": "post_verdict_check" in receipt,
            "modified": modified.date().isoformat(),
            # harmonic-forge#890: every entry, for the by-arm report's
            # issue-level bucketing, and the post-verdict check's survivors.
            "entries": passes,
            "post_verdict_surviving": (receipt.get("post_verdict_check") or {}).get("surviving")
            if isinstance(receipt.get("post_verdict_check"), dict) else None,
            # harmonic-forge#1189: the stop-rule shadow on the post-verdict check.
            "post_verdict_shadow": ((receipt.get("post_verdict_check") or {}).get("stop_rule_shadow")
                                    or {}).get("decision")
            if isinstance(receipt.get("post_verdict_check"), dict) else None,
            # Every pass of every epoch: a reforged issue's earlier epoch was
            # spent too (#889 preclose pass 1), unlike the cap's current().
            "costs": [_cost_row(issue, f"{number}" if not int(p.get("epoch") or 0)
                                else f"{number} (epoch {int(p.get('epoch') or 0)})", p)
                      for number, p in _numbered(passes)],
        })
    return out


def _numbered(passes: list[dict]) -> list[tuple[int, dict]]:
    """Each pass with its number within its own epoch."""
    seen: dict[int, int] = {}
    out = []
    for p in passes:
        epoch = int(p.get("epoch") or 0)
        seen[epoch] = seen.get(epoch, 0) + 1
        out.append((seen[epoch], p))
    return out


def _cost_row(issue: str, number: object, entry: dict) -> dict:
    return {"issue": issue, "pass": number, "sha": str(entry.get("sha") or "")[:12],
            **preclose_passes.pass_cost_view(entry)}


def _number(value: object) -> str:
    return f"{value:,}" if isinstance(value, int) else ""


def render_costs(table: list[dict]) -> str:
    """Per-pass cost (harmonic-forge#889), with a median/total footer."""
    passes = [cost for r in table for cost in r.get("costs", [])]
    lines = ["| Issue | Pass | Head | Panel tokens | Panel ms | Codex check ms |",
             "|---|---|---|---|---|---|"]
    for c in passes:
        # n/a: cost unavailable, or a pass recorded before harmonic-forge#889.
        measured = c["panel"] == "measured"
        codex = _number(c["codex_ms"]) + (" (fell back)" if c["codex"] == "fallback" else "")
        lines.append(f"| {c['issue']} | {c['pass']} | {c['sha']} | "
                     f"{_number(c['tokens']) if measured else 'n/a'} | "
                     f"{_number(c['ms']) if measured else 'n/a'} | {codex} |")
    counted = [c["tokens"] for c in passes if c["panel"] == "measured"]
    median = f"{statistics.median(counted):,.0f}" if counted else "n/a"
    # The Codex share counts a check that returned a verdict. A fallback spent
    # its time (shown above) but checked nothing, and a pass from before #889
    # is unknown: both are outside the share, and both are counted aloud.
    known = [c for c in passes if c["codex"] in ("ran", "not-run")]
    fallbacks = sum(1 for c in passes if c["codex"] == "fallback")
    share = (f"{sum(1 for c in known if c['codex'] == 'ran')}/{len(known)} measured"
             + (f", {fallbacks} fell back without a verdict" if fallbacks else ""))
    lines += ["", f"{len(passes)} pass(es); panel tokens median {median}, "
                  f"total {sum(counted):,} over {len(counted)} measured; Codex check ran on {share}. "
                  "Excludes the Lane 1 session's own orchestration cost, which it cannot read."]
    return "\n".join(lines)


def render(table: list[dict]) -> str:
    lines = ["| Issue | Passes (completed heads) | Epochs | Forced past cap | Surviving at last pass | Post-verdict check | Receipt date |",
             "|---|---|---|---|---|---|---|"]
    for r in table:
        lines.append(f"| {r['issue']} | {r['passes']} | {r['epochs']} | {'yes' if r['forced'] else 'no'} | "
                     f"{r['surviving_last']} | {'yes' if r['post_verdict_check'] else 'no'} | {r['modified']} |")
    counted = [r["passes"] for r in table]
    mean = sum(counted) / len(counted) if counted else 0.0
    lines += ["", f"{len(table)} issue(s); mean passes per issue {mean:.2f}; "
                  f"{sum(1 for r in table if r['passes'] >= 2)} took two or more; "
                  f"{sum(1 for r in table if r['forced'])} forced past the cap."]
    return "\n".join(lines)


ARM_ROWS = ("manual", "workflow", preclose_enrollment.PRE_EXPERIMENT, "overridden", "mixed", "unarmed", "other")


def _entry_label(entry: dict) -> str | None:
    """An entry's row label: None (no arm), `pre-experiment` (never enrolled,
    including entries written before #890's PATCH, whose arm said so), or the
    arm it ran."""
    arm = entry.get("arm")
    if not arm:
        return None
    if preclose_enrollment.PRE_EXPERIMENT in (arm, entry.get("arm_assigned")) \
            or entry.get("arm_enrolled") is False:
        return preclose_enrollment.PRE_EXPERIMENT
    return arm


def issue_arm(entries: list[dict]) -> str:
    """harmonic-forge#890: one bucket per ISSUE, never per entry, so a
    two-pass issue is never split into two one-pass issues. `mixed` is only an
    issue whose entries mix armed and unarmed passes (a pre-#890 pass and an
    armed one); an issue that changed arm is bucketed by its newest pass, with
    an override shown as `overridden` (#890 sticky-wicket PATCH)."""
    labels = [_entry_label(entry) for entry in entries]
    if not entries or set(labels) == {None}:
        return "unarmed"
    # A never-enrolled pass beside an armed one mixes them too (#890
    # post-verdict 2): neither the baseline nor an arm may claim the issue.
    if None in labels or (preclose_enrollment.PRE_EXPERIMENT in labels and len(set(labels)) > 1):
        return "mixed"
    if entries[-1].get("arm_overridden") and labels[-1] != preclose_enrollment.PRE_EXPERIMENT:
        return "overridden"
    # An arm this report does not know is shown, never a crash (#890 pass 1).
    known = preclose_enrollment.ARMS + (preclose_enrollment.PRE_EXPERIMENT,)
    return labels[-1] if labels[-1] in known else "other"


def override_directions(issues: list[dict]) -> str:
    """Which arm each overridden issue left, from the `arm_assigned` its
    newest pass carries: the hash's assignment, which the override undid."""
    moves: dict[str, int] = {}
    for r in issues:
        newest = (r.get("entries") or [{}])[-1]
        key = f"assigned {newest.get('arm_assigned') or '?'}, ran {newest.get('arm') or '?'}"
        moves[key] = moves.get(key, 0) + 1
    return "; ".join(f"{count} {key}" for key, count in sorted(moves.items())) or "none"


def _median(values: list[int]) -> str:
    return f"{statistics.median(values):,.0f}" if values else "n/a"


def render_by_arm(table: list[dict]) -> str:
    """The A/B comparison (harmonic-forge#890): one row per arm, computed over
    each issue's full entry list. The arm is read off the entry; cost figures
    go through `pass_cost_view`, unwidened."""
    # One row per issue, whatever files fed it (#890 reforge): entries merged
    # by head SHA, so the per-issue contract holds by construction.
    issues_by_key: dict[str, dict] = {}
    for r in table:
        held = issues_by_key.setdefault(r["issue"], {**r, "entries": []})
        shas = {e.get("sha") for e in held["entries"]}
        held["entries"] += [e for e in r.get("entries") or [] if not e.get("sha") or e.get("sha") not in shas]
    buckets: dict[str, list[dict]] = {name: [] for name in ARM_ROWS}
    for r in issues_by_key.values():
        buckets[issue_arm(r["entries"])].append(r)
    lines = ["| Arm | Issues | Passes (current / all epochs) | Passes per issue (current / all) | "
             "Panel tokens per measured pass (median / total; measured of passes) | Panel ms (median) | Raised per pass (of counted) | "
             "Survivors per pass | Dismissal rate | Needed pass 2 | Post-verdict survivors | "
             "Codex check triggered | Codex ms (median) | Total cost |",
             "|" + "---|" * 14]
    for name in ARM_ROWS:
        issues = buckets[name]
        entries = [e for r in issues for e in r.get("entries") or []]
        current = [e for r in issues for e in preclose_passes.current(r.get("entries") or [])]
        views = [preclose_passes.pass_cost_view(e) for e in entries]
        tokens = [v["tokens"] for v in views if v["panel"] == "measured"]
        panel_ms = [v["ms"] for v in views if v["panel"] == "measured"]
        codex_ms = [v["codex_ms"] for v in views if v["codex"] in ("ran", "fallback")
                    and isinstance(v["codex_ms"], int)]
        # A fallback triggered the check too: it is in the trigger rate's
        # denominator and numerator (#890 preclose pass 1, denominator).
        known = [v for v in views if v["codex"] in ("ran", "not-run", "fallback")]
        # A call run though not required (harmonic-forge#1641) was not
        # triggered: it stays in the denominator, out of the numerator.
        triggered = [v for v in known if v["codex"] in ("ran", "fallback") and not v["unrequired"]]
        fallbacks = sum(1 for v in triggered if v["codex"] == "fallback")
        # Finding counts only over passes that recorded them (#889 onward), so
        # raised and survivors per pass share one denominator.
        counted = [e for e in entries if e.get("raised") is not None]
        raised = sum(int(e.get("raised") or 0) for e in counted)
        dismissed = sum(int(e.get("dismissed") or 0) for e in counted)
        surviving = sum(int(e.get("surviving") or 0) for e in counted)
        # harmonic-forge#1836: a ruled-residual dismissal is an earlier ruling,
        # not panel noise, so the rate measures dismissals of new findings only.
        residual = sum(int(e.get("residual_dismissed") or 0) for e in counted)
        new_raised = raised - residual
        n, per = len(issues), (lambda count: f"{count / len(issues):.2f}" if issues else "n/a")
        rate = f"{(dismissed - residual) / new_raised:.0%}" if new_raised else "n/a"
        codex = (f"{len(triggered)}/{len(known)}"
                 + (f", {fallbacks} fell back" if fallbacks else ""))
        post = [r["post_verdict_surviving"] for r in issues if r.get("post_verdict_surviving") is not None]
        lines.append(
            f"| {name} | {n} | {len(current)} / {len(entries)} | {per(len(current))} / {per(len(entries))} | "
            f"{_median(tokens)} / {sum(tokens):,} ({len(tokens)} of {len(entries)}) | {_median(panel_ms)} | "
            f"{f'{raised / len(counted):.2f} ({len(counted)})' if counted else 'n/a'} | "
            f"{f'{surviving / len(counted):.2f}' if counted else 'n/a'} | {rate} | "
            f"{sum(1 for r in issues if len(preclose_passes.current(r.get('entries') or [])) >= 2)} | "
            f"{sum(post) if post else 'n/a'} | {codex} | {_median(codex_ms)} | "
            f"{sum(tokens):,} panel tokens; {sum(panel_ms) + sum(codex_ms):,} ms"
            # An unmeasured pass is never free (#890 preclose pass 2, undercount).
            f"{f'; {len(entries) - len(tokens)} pass(es) not measured' if len(entries) > len(tokens) else ''} |")
    split = (f"{len(buckets['manual'])} manual / {len(buckets['workflow'])} workflow; outside the "
             "comparison: " + ", ".join(f"{len(buckets[name])} {name}" for name in ARM_ROWS[2:])
             + f"; overrides: {override_directions(buckets['overridden'])}")
    lines += ["", f"n per arm: {split}. The comparison is not yet meaningful below 8 issues per arm. "
                  "Codex tokens are not measured: the envelope records no usage. Overridden, mixed, "
                  "pre-experiment, unarmed and other issues are never counted in an arm. Passes are shown "
                  "for the current epoch and for all epochs, so a reforge is not read as an arm "
                  "failing to converge."]
    return "\n".join(lines)


def _hours(start: object, end: object) -> float | None:
    try:
        a = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (b - a).total_seconds() / 3600


def shadow_stats(table: list[dict]) -> dict:
    """harmonic-forge#1189 AC5. Hours from pass 2 to the first shadow ACCEPT
    (at or after pass 2), and the 1.49h baseline's own endpoints: pass 2 to the
    last pass, over issues with three or more passes. UNKNOWN is counted on its
    own and never read as ACCEPT."""
    to_accept, to_last = [], []
    counts = {"ACCEPT": 0, "CONTINUE": 0, "UNKNOWN": 0, "none": 0}
    for row in table:
        passes = [e for e in row.get("entries", []) if isinstance(e, dict)]
        for entry in passes:
            decision = (entry.get("stop_rule_shadow") or {}).get("decision")
            counts[decision if decision in counts else "none"] += 1
        if len(passes) < 2:
            continue
        start = passes[1].get("completed_at")
        if len(passes) >= 3:
            hours = _hours(start, passes[-1].get("completed_at"))
            if hours is not None:
                to_last.append(hours)
        accept = next((e for e in passes[1:]
                       if (e.get("stop_rule_shadow") or {}).get("decision") == "ACCEPT"), None)
        if accept is not None:
            hours = _hours(start, accept.get("completed_at"))
            if hours is not None:
                to_accept.append(hours)
    return {"counts": counts, "to_accept": to_accept, "to_last": to_last}


def unknown_reasons(table: list[dict]) -> dict[str, dict[str, int]]:
    """harmonic-forge#1767 AC5: per shadow rule version, how many unknown
    reasons of each kind the UNKNOWN pass decisions carry. A record with no
    rule_version is version 1 (#1189's own)."""
    split: dict[str, dict[str, int]] = {}
    for row in table:
        for entry in row.get("entries", []):
            shadow = (entry or {}).get("stop_rule_shadow") if isinstance(entry, dict) else None
            if not isinstance(shadow, dict) or shadow.get("decision") != "UNKNOWN":
                continue
            version = str(shadow.get("rule_version") or 1)
            bucket = split.setdefault(version, {})
            for reason in shadow.get("reasons") or []:
                if isinstance(reason, dict) and reason.get("class") == "unknown":
                    why = str(reason.get("why") or "?").split(":", 1)[0]
                    bucket[why] = bucket.get(why, 0) + 1
    return split


def render_shadow(table: list[dict]) -> str:
    """The stop-rule shadow against what actually happened (harmonic-forge#1189 AC5)."""
    lines = ["issue | shadow per pass | passes | forced | post-verdict (shadow)",
             "--- | --- | --- | --- | ---"]
    for row in table:
        decisions = [(e.get("stop_rule_shadow") or {}).get("decision") or "-"
                     for e in row.get("entries", []) if isinstance(e, dict)]
        post = (f"yes ({row.get('post_verdict_shadow') or '-'})"
                if row.get("post_verdict_check") else "no")
        lines.append(f"{row['issue']} | {' '.join(decisions) or '-'} | {row['passes']} | "
                     f"{'yes' if row['forced'] else 'no'} | {post}")
    stats = shadow_stats(table)
    c = stats["counts"]
    med = (lambda v: f"{statistics.median(v):.2f}h (n={len(v)})" if v else "n/a (n=0)")
    lines += ["", f"shadow decisions: {c['ACCEPT']} ACCEPT, {c['CONTINUE']} CONTINUE, "
                  f"{c['UNKNOWN']} UNKNOWN, {c['none']} not recorded",
              f"median pass 2 -> first shadow ACCEPT: {med(stats['to_accept'])}",
              f"median pass 2 -> last pass (3+ passes, the baseline's endpoints): {med(stats['to_last'])}"]
    for version, reasons in sorted(unknown_reasons(table).items()):
        parts = ", ".join(f"{why} {n}" for why, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0])))
        lines.append(f"UNKNOWN reasons, rule version {version}: {parts or 'none'}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path, default=Path.home() / ".claude" / "state" / "preclose")
    parser.add_argument("--archive", type=Path, default=ARCHIVE,
                        help="The #826 receipt archive, for pass counts before #834's history.")
    parser.add_argument("--since", help="Only receipts written on or after this date (YYYY-MM-DD).")
    parser.add_argument("--by-arm", action="store_true",
                        help="The A/B comparison by panel arm (harmonic-forge#890).")
    parser.add_argument("--shadow", action="store_true",
                        help="The stop-rule shadow against the actual outcome (harmonic-forge#1189).")
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc) if args.since else None
    print(report(args.dir, since, args.archive, by_arm=args.by_arm, shadow=args.shadow))


def report(directory: Path, since: datetime | None, archive: Path, by_arm: bool = False,
           shadow: bool = False) -> str:
    """The table plus any undercount warning, all on stdout, so a report
    redirected to a file carries its own caveat (F838 sticky-wicket PATCH)."""
    skipped: list[str] = []
    found = rows(directory, since, archive, skipped)
    table = (render_shadow(found) if shadow else render_by_arm(found) if by_arm
             else render(found) + "\n\n" + render_costs(found))
    warnings = []
    if not any(archive.glob("**/preclose-receipts/*.jsonl.gz")):
        warnings.append(f"WARNING: no receipt archive under {archive}; issues closed before "
                        "harmonic-forge#834 are counted as one pass each (an undercount).")
    if skipped:
        warnings.append(f"WARNING: {len(skipped)} archive file(s) or line(s) could not be read; "
                        "pass counts for issues they held may be undercounted.")
    return "\n".join(warnings + ([""] if warnings else []) + [table])


if __name__ == "__main__":
    main()
