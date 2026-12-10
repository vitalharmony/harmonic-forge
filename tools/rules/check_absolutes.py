#!/usr/bin/env python3
"""Cross-repo completeness sweep for the "no lane closes/merges on its own"
family of rules (harmonic-forge#524).

WHY THIS EXISTS
------------------
Two preclose-inspection rounds on harmonic-forge#524 each found real,
unamended sites still stating the operator-only-close absolute after the
carve-out (R-0351) was added elsewhere. Both rounds were a human/agent
re-reading the corpus by memory and grep, and each pass missed sites the
other pass (or a subsequent cold pass) found. `check_rule_drift.py` cannot
catch this class of drift: it verifies a rule's own text hasn't silently
changed, not that a *different* rule states something the corpus as a whole
no longer agrees with.

This script converts "did we find every site?" from a judgment call into a
check: it greps every annotated rule span in both registries (own + sibling)
for the absolute's known phrasings, and fails if any matching rule lacks an
`excepted_by` field (or an explicit allowlist entry for a rule that legitimately
restates the absolute in a narrower, still-consistent scope).

The siblings are every onboarded project's `.claude/rules/registry.toml`,
derived by `registry_sources.sibling_registries()` (harmonic-forge#1572), each
read against its own checkout root. An explicit `--sibling` never reads the
manifest; `--sibling-root` is accepted only with it, because one root cannot
serve several derived siblings.

Exit 0 clean or skipped (no sibling found by derivation: not "clean," it's
"nothing was compared," matching check_cross_registry.py), 1 on a real
finding, 2 on a configuration error: a stale explicit `--sibling`, a
`--sibling-root` without `--sibling`, a missing sibling root, or an
unreadable manifest.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_rule_drift import excepters, extract_spans  # noqa: E402

_HERE = Path(__file__).resolve().parent
_DEFAULT_REGISTRY = _HERE / "registry.toml"

import registry_sources  # noqa: E402
from check_cross_registry import NO_SIBLING, find_siblings  # noqa: E402

#: Phrasings observed live across the corpus naming the close/merge-authority
#: absolute. Not a semantic parser -- a documented, extendable allowlist of
#: the wording this family of rules has actually used. A new phrasing that
#: slips past this needs a pattern added here, the same way a new field needs
#: adding to _KNOWN_FIELDS in check_rule_drift.py.
_ABSOLUTE_PATTERNS = [
    re.compile(r"no\s+lane\s+closes[a-z\s/]*on\s+its\s+own", re.IGNORECASE),
    re.compile(r"no\s+lane\s+closes\s+or\s+merges", re.IGNORECASE),
    re.compile(r"only\s+the\s+operator.s\s+explicit\s+.{0,40}instruction\s+authorizes\s+closure", re.IGNORECASE),
    re.compile(r"closing\s+requires\s+(the\s+human\s+operator|marc).s\s+explicit", re.IGNORECASE),
    re.compile(r"closes/merges\s+(on\s+its\s+own|without)", re.IGNORECASE),
    # harmonic-forge#524 round 3: R-0300's phrasing ("does not push, merge, or
    # close an issue without explicit operator instruction") matched none of
    # the above -- caught by preclose-inspection, not this list, which is
    # exactly the failure mode this script exists to remove. Pattern list is
    # a maintained allowlist, not a parser; a new phrasing needs a pattern
    # added here, same as a new registry field needs adding to
    # check_rule_drift.py's _KNOWN_FIELDS.
    re.compile(r"does\s+not\s+(push,?\s+)?merge,?\s+or\s+close\s+an?\s+issue\s+without", re.IGNORECASE),
    re.compile(r"never\s+a\s+unilateral\s+close", re.IGNORECASE),
    re.compile(r"unilateral\s+(close|merge)", re.IGNORECASE),
]

#: Rules that legitimately restate the absolute in a scope that is still
#: fully consistent with it (never overridden) -- named explicitly rather
#: than silently exempted, per harmonic-forge#524's own review finding that
#: an unenumerated exemption is exactly the failure mode this script exists
#: to remove. Each entry names why.
_ALLOWLIST: dict[str, str] = {
    "R-0351": "the carve-out rule itself; it quotes R-0224's wording verbatim "
              "as a citation identifying what it excepts, not as a restatement "
              "binding on itself.",
}


def load(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def matching_rules(registry_path: Path, root: Path) -> list[tuple[str, str]]:
    """`[(rule_id, matched_phrase)]` for every rule whose span states the
    absolute, across every file the registry's rows reference."""
    data = load(registry_path)
    by_file: dict[str, dict[str, str]] = {}
    hits: list[tuple[str, str]] = []
    for rule in data.get("rule", []):
        rid = rule.get("id")
        file_rel = rule.get("file")
        if not rid or not file_rel:
            continue
        if file_rel not in by_file:
            path = root / file_rel
            by_file[file_rel] = extract_spans(path) if path.exists() else {}
        span = by_file[file_rel].get(rid, "")
        for pattern in _ABSOLUTE_PATTERNS:
            m = pattern.search(span)
            if m:
                hits.append((rid, m.group(0)))
                break
    return hits


def check(own_registry: Path, own_root: Path, *siblings: tuple[Path, Path]) -> list[str]:
    """Findings for the own registry and every `(sibling registry, sibling root)`
    in one pass (harmonic-forge#1572 pass 1): the own registry's sites are
    checked once, against the own rows plus every sibling's, and with more than
    one sibling each sibling finding names its sibling."""
    own_by_id = {r["id"]: r for r in load(own_registry).get("rule", []) if r.get("id")}
    sibling_by_ids = [{r["id"]: r for r in load(reg).get("rule", []) if r.get("id")}
                      for reg, _ in siblings]
    every_sibling = {k: v for by_id in sibling_by_ids for k, v in by_id.items()}
    sites = [(hit, {**every_sibling, **own_by_id}, "")
             for hit in matching_rules(own_registry, own_root)]
    for (registry, root), sibling_by_id in zip(siblings, sibling_by_ids):
        tag = f"(sibling: {registry}) " if len(siblings) > 1 else ""
        sites += [(hit, {**own_by_id, **sibling_by_id}, tag)
                  for hit in matching_rules(registry, root)]

    failures: list[str] = []
    for (rid, phrase), all_by_id, tag in sites:
        rule = all_by_id.get(rid, {})
        named = excepters(rule)
        if named:
            # harmonic-forge#874: excepted_by may be a list (R-0208 names both
            # R-0374 and R-0378); every excepting rule must name this one back.
            for name in named:
                excepter = all_by_id.get(name)
                if excepter is None:
                    failures.append(
                        f"{tag}{rid} names excepted_by={name!r}, which exists in neither registry."
                    )
                elif rid not in (excepter.get("exception_to") or []):
                    failures.append(
                        f"{tag}{rid} states the close/merge absolute (matched {phrase!r}) and names "
                        f"excepted_by={name!r}, but that rule's exception_to does "
                        f"not list {rid!r} back."
                    )
            continue
        if rid in _ALLOWLIST:
            continue
        failures.append(
            f"{tag}{rid} states the close/merge absolute (matched {phrase!r}) with no "
            f"excepted_by field and no _ALLOWLIST entry. If R-0351 (or its own successor) "
            f"is meant to except it, add excepted_by/exception_to to both rows; if this "
            f"rule is a genuinely different, still-consistent scope, add it to "
            f"_ALLOWLIST with a one-line reason."
        )
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--registry", type=Path, default=_DEFAULT_REGISTRY)
    parser.add_argument("--root", type=Path, default=_HERE.parent.parent)
    parser.add_argument("--sibling", type=Path, default=None)
    parser.add_argument("--sibling-root", type=Path, default=None)
    args = parser.parse_args()

    if args.sibling_root is not None and args.sibling is None:
        print("check_absolutes: --sibling-root needs an explicit --sibling; the derived "
              "siblings each use their own checkout root.", file=sys.stderr)
        return 2
    try:
        siblings = find_siblings(args.sibling, args.registry)
    except registry_sources.ManifestError as exc:
        print(f"check_absolutes: cannot derive the sibling registries: {exc}", file=sys.stderr)
        return 2
    if not siblings:
        # harmonic-forge#524 round 3: an explicit --sibling/--sibling-root
        # that goes stale (the registry moved or was renamed) must fail
        # loudly, not read as the routine "single-repo checkout, nothing to
        # compare" case. Only the derived path (no --sibling given) gets the
        # informational exit 0 that matches check_cross_registry.py's own
        # convention.
        if args.sibling is not None:
            print(f"check_absolutes: --sibling {args.sibling} does not exist. "
                  f"This is a configuration error, not a single-repo checkout -- "
                  f"an explicit path was given and it is wrong.", file=sys.stderr)
            return 2
        print(f"check_absolutes SKIPPED — {NO_SIBLING}")
        print("  (single-repo checkout; this is not a pass, nothing was compared)")
        return 0

    pairs: list[tuple[Path, Path]] = []
    for sibling in siblings:
        sibling_root = args.sibling_root or sibling.parent.parent.parent
        if not sibling_root.exists():
            print(f"check_absolutes: sibling-root {sibling_root} does not exist -- "
                  f"cross-repo spans cannot be read. Configuration error.", file=sys.stderr)
            return 2
        pairs.append((sibling, sibling_root))
    failures = check(args.registry, args.root, *pairs)
    if failures:
        print(f"check_absolutes: {len(failures)} finding(s)", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print("check_absolutes: clean. Every close/merge-absolute site is either "
          "reciprocally excepted or allowlisted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
