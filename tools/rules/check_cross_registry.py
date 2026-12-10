#!/usr/bin/env python3
"""Cross-registry rule-ID check (harmonic-forge#454).

WHY THIS EXISTS SEPARATELY FROM check_rule_drift.py
------------------------------------------------------
`check_rule_drift.py` reads exactly one registry, and that is the defect this
tool covers. Two repos hold registries sharing one ID space; each allocated
`max(id) + 1` over its own file; so forge's `--next-id` returned `R-0253`
while hrse already owned `R-0253..R-0329`. Both drift checks reported clean,
because neither could see the other's file. Banding (`band_min`/`band_max`)
prevents new collisions at allocation time; this catches the ones banding
cannot — a hand-edited ID, a wrong band declaration, or two branches in two
repos racing.

WHY A MISSING SIBLING IS NOT "CLEAN"
---------------------------------------
A single-repo checkout has no sibling to compare against. Reporting that as a
pass would be the harmonic-forge#440 shape: a check that silently no-ops looks
exactly like a check that passed. This prints an explicit `skipped` line naming
where it looked, and the caller can tell the two apart.

WHERE THE SIBLINGS COME FROM
-------------------------------
`registry_sources.sibling_registries()` (harmonic-forge#1572): one
`.claude/rules/registry.toml` per onboarded project in `projects.toml`, and
every one is compared. An explicit `--sibling` never reads the manifest, so a
caller that names its sibling (hrse's CI does) cannot fail on a fault in
forge's manifest. With no `--sibling`, an unreadable manifest exits 2.

THE ACCEPTED OUT-OF-BAND RANGE
---------------------------------
hrse's `R-0253..R-0329` sit inside forge's band. They merged before banding
existed and they stay put — an ID that moves is not a stable ID, which is the
whole product of harmonic-forge#447. The exception is declared in the owning
registry's own `accepted_out_of_band` key, not hardcoded here, so it is visible
to anyone reading that file and a second exception needs no code change.

Exit 0 clean or skipped, 1 on a real finding, 2 on an unreadable manifest.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_DEFAULT_REGISTRY = _HERE / "registry.toml"

sys.path.insert(0, str(_HERE))
import registry_sources  # noqa: E402

#: The SKIPPED line's account of where it looked (harmonic-forge#1572).
NO_SIBLING = ("no onboarded project in projects.toml has "
              f"{registry_sources.REGISTRY_RELPATH}")

_RANGE = re.compile(r"^R-(\d{4})\.\.R-(\d{4})$")


def load(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def ids_of(data: dict) -> dict[int, str]:
    """`{numeric id: rule id}` for one registry."""
    out: dict[int, str] = {}
    for rule in data.get("rule", []):
        rid = rule.get("id")
        if rid:
            out[int(rid.split("-")[1])] = rid
    return out


def accepted(data: dict) -> set[int]:
    """Numeric ids this registry declares as legitimately outside its band."""
    allowed: set[int] = set()
    for spec in data.get("accepted_out_of_band", []) or []:
        match = _RANGE.match(spec)
        if not match:
            raise SystemExit(f"unparseable accepted_out_of_band entry: {spec!r}")
        low, high = int(match.group(1)), int(match.group(2))
        allowed |= set(range(low, high + 1))
    return allowed


def check(own_path: Path, *sibling_paths: Path) -> list[str]:
    """Every finding for `own_path` against all of `sibling_paths`, in one
    pass: the own registry's band is checked once, not once per sibling, and
    with more than one sibling each sibling finding names its sibling
    (harmonic-forge#1572 pass 1)."""
    own = load(own_path)
    own_ids = ids_of(own)
    failures: list[str] = []
    banded = [("own registry", own, own_ids)]

    for sibling_path in sibling_paths:
        sibling = load(sibling_path)
        sibling_ids = ids_of(sibling)
        tag = f" (sibling: {sibling_path})" if len(sibling_paths) > 1 else ""
        shared = sorted(set(own_ids) & set(sibling_ids))
        if shared:
            failures.append(
                f"{len(shared)} id(s) present in BOTH registries{tag}: "
                f"{', '.join(own_ids[i] for i in shared[:10])}"
                f"{' …' if len(shared) > 10 else ''}. One of them must be reallocated."
            )
        banded.append((f"sibling registry{tag and ' ' + str(sibling_path)}", sibling,
                       sibling_ids))

    for label, data, ids in banded:
        low, high = data.get("band_min"), data.get("band_max")
        if low is None or high is None:
            failures.append(f"{label} declares no band (band_min/band_max)")
            continue
        allowed = accepted(data)
        stray = sorted(i for i in ids if not (low <= i <= high) and i not in allowed)
        if stray:
            failures.append(
                f"{label} has {len(stray)} id(s) outside its band "
                f"{low}..{high} and not in accepted_out_of_band: "
                f"{', '.join(ids[i] for i in stray[:10])}"
                f"{' …' if len(stray) > 10 else ''}"
            )
    return failures


def find_siblings(explicit: Path | None, own: Path | None = None) -> list[Path]:
    """`[explicit]` when given (and existing, else `[]`), never reading the
    manifest; otherwise every project's sibling registry, minus `own`.
    Raises `ManifestError` only on the derived path."""
    if explicit is not None:
        return [explicit] if explicit.exists() else []
    mine = own.resolve() if own is not None else None
    return [s for s in registry_sources.sibling_registries() if s.resolve() != mine]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--registry", type=Path, default=_DEFAULT_REGISTRY)
    parser.add_argument("--sibling", type=Path, default=None,
                        help="sibling registry; derived from projects.toml when omitted")
    args = parser.parse_args()

    try:
        siblings = find_siblings(args.sibling, args.registry)
    except registry_sources.ManifestError as exc:
        print(f"cross-registry: cannot derive the sibling registries: {exc}", file=sys.stderr)
        return 2
    if not siblings:
        looked = f"sibling registry not found at {args.sibling}" if args.sibling else NO_SIBLING
        print(f"cross-registry check SKIPPED — {looked}")
        print("  (single-repo checkout; this is not a pass, nothing was compared)")
        return 0

    failures = check(args.registry, *siblings)
    if failures:
        print(f"cross-registry: {len(failures)} finding(s)", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    own_n = len(ids_of(load(args.registry)))
    for sibling in siblings:
        sib_n = len(ids_of(load(sibling)))
        print(f"cross-registry: clean. {own_n} + {sib_n} ids, no overlap, none stray "
              f"(sibling: {sibling})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
