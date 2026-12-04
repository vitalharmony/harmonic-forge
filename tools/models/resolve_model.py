#!/usr/bin/env python3
"""Resolve a model family to the latest model in it (harmonic-forge#938).

    resolve_model.py <family>   print the latest model ID for a family
    resolve_model.py --list     print `family<TAB>id` for every family (`-` when unresolvable)

Exit 0 resolved, 1 the family's provider could not resolve it and no last
good answer is cached (reason on stderr), 2 unknown family.

Last good answer (harmonic-forge#1744, operator D163): each successful CLI
resolve of a catalog family is cached, atomically, under
`~/.claude/state/model-catalog/<family>.json` (`HARMONIC_FORGE_MODEL_CACHE_DIR`
overrides it; tests must set it, and a test process never writes the real
directory). When a later lookup fails the CLI prints the cached id, says so on
stderr and exits 0; either way the failure emits one `model-catalog` telemetry
event, which `tools/lane/tick_scan.py` raises to the operator once per
(family, reason) until a later success re-arms it. `resolve()` stays strict:
an in-process caller (`sticky_receipt.py record --xf`) checks the envelope
against what it resolved and must never be handed an older id silently.

Providers:
- claude: the family alias itself (`opus` ...). Claude Code resolves the alias
  to the latest model (`claude -p --model opus` reports `claude-opus-5-5`,
  verified 2026-10-07). `haiku` is unexercised in forge; kept for symmetry.
- codex: Codex's own catalog, `codex debug models`. A family's latest is the
  `visibility == "list"` entry with no `upgrade`, lowest `priority`. The answer
  is the newest model the LOCAL `codex` binary knows about: offline, the
  command silently serves its bundled catalog, which can be older.

Usage with the operator's Sol profile (the profile file is not edited). Bind
the result first: inside `-m "$(...)"` an exit 1 is discarded and codex gets
an empty model, silently running its default.

    m=$(python3 ~/harmonic-forge/tools/models/resolve_model.py sol) && codex exec -p sol -m "$m" ...

`--list` with a hung `codex` binary: the lister's memo does not cache a
failure, so each codex family waits out its own 30 s timeout (about 120 s for
four). Accepted (operator, harmonic-forge#938): `--list` is for people, and a
fast failure costs nothing extra.
"""

from __future__ import annotations

import datetime
import functools
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
from model_tier_gate import _codex_family  # noqa: E402

CODEX_TIMEOUT_SECONDS = 30  # a hung binary, not an offline guard

CACHE_ENV = "HARMONIC_FORGE_MODEL_CACHE_DIR"
#: The operator's real cache, the one literal for it; a test never writes it.
REAL_CACHE_DIR = Path.home() / ".claude" / "state" / "model-catalog"
TESTING_ENV = "HARMONIC_FORGE_TESTING"
#: A telemetry attr over 200 characters reads as a body and is refused.
DETAIL_MAX = 199


@functools.lru_cache(maxsize=1)
def list_codex() -> tuple[dict, ...]:
    """Current Codex models as `{"id", "family", "rank"}`, lower rank = newer.

    Raises on a non-zero exit, a timeout, or output that is not the catalog.
    """
    result = subprocess.run(["codex", "debug", "models"], capture_output=True,
                            text=True, timeout=CODEX_TIMEOUT_SECONDS)
    if result.returncode:
        raise RuntimeError(f"codex debug models exited {result.returncode}: "
                           f"{result.stderr.strip()}")
    models = json.loads(result.stdout)["models"]
    return tuple(
        {"id": entry["slug"], "family": _codex_family(entry["slug"]),
         "rank": entry["priority"]}
        for entry in models
        # `upgrade` is present and null on current entries: test truthiness,
        # never key presence.
        if entry.get("visibility") == "list" and not entry.get("upgrade")
    )


# A provider is either {"aliases": {family: id}} or {"lister": fn}, where fn
# returns [{"id", "family", "rank"}] and the lowest rank in a family wins.
PROVIDERS: dict[str, dict | None] = {
    "claude": {"aliases": {f: f for f in ("opus", "sonnet", "haiku", "fable")}},
    "codex": {"lister": list_codex},
    # Adding a provider: replace this stub with one of the two shapes above,
    # e.g. {"aliases": {"newfam": "newfam-latest"}} or {"lister": list_newprov},
    # then map its families in FAMILIES below. A new family on an existing
    # provider is one FAMILIES line (plus an alias entry for alias providers).
    "example": None,
}

FAMILIES: dict[str, str] = {
    "opus": "claude", "sonnet": "claude", "haiku": "claude", "fable": "claude",
    "sol": "codex", "terra": "codex", "luna": "codex", "astra": "codex",
}


def resolve(family: str) -> str:
    """Latest model ID for `family`. KeyError unknown; LookupError unresolvable."""
    provider = PROVIDERS[FAMILIES[family]]
    if "aliases" in provider:
        return provider["aliases"][family]
    entries = [e for e in provider["lister"]() if e["family"] == family]
    if not entries:
        raise LookupError(f"no current model in family {family!r}")
    return min(entries, key=lambda e: e["rank"])["id"]


def cache_dir() -> Path:
    return Path(os.environ.get(CACHE_ENV) or REAL_CACHE_DIR).expanduser()


def _refuses_real_cache(root: Path) -> bool:
    """A test process never writes the operator's real cache (pitch N3): the
    harmonic-forge#907 telemetry guard, applied here. In-process a test is
    marked by `unittest` being imported; a subprocess a test launched, by the
    inherited `HARMONIC_FORGE_TESTING=1`."""
    if not ("unittest" in sys.modules or os.environ.get(TESTING_ENV) == "1"):
        return False
    try:
        return root.resolve() == REAL_CACHE_DIR.resolve()
    except OSError:
        return True


def _cached_family(family: str) -> bool:
    """Only a catalog (lister) family can fail, so only one is cached."""
    return "lister" in (PROVIDERS[FAMILIES[family]] or {})


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def write_cache(family: str, model: str) -> None:
    """Record ``model`` as ``family``'s last good answer, atomically. Best
    effort: a cache that cannot be written never fails the resolve."""
    root = cache_dir()
    if _refuses_real_cache(root):
        print(f"resolve_model: test process: not writing the real cache {root} "
              f"(set {CACHE_ENV}) -- harmonic-forge#1744", file=sys.stderr)
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
        payload = {"family": family, "model": model, "resolved_at": _now().isoformat()}
        with tempfile.NamedTemporaryFile("w", dir=root, prefix=f".{family}.", delete=False,
                                         encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(handle.name, root / f"{family}.json")
    except OSError as exc:
        print(f"resolve_model: cannot write the model cache: {exc}", file=sys.stderr)


def read_cache(family: str) -> dict | None:
    """``family``'s last good answer, or None when absent or unreadable."""
    try:
        data = json.loads((cache_dir() / f"{family}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not (isinstance(data, dict) and data.get("family") == family
            and isinstance(data.get("model"), str) and data["model"].strip()):
        return None
    return data


def _age_s(cached: dict | None) -> int | None:
    try:
        then = datetime.datetime.fromisoformat(str((cached or {})["resolved_at"]))
    except (KeyError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=datetime.timezone.utc)
    return max(0, int((_now() - then).total_seconds()))


def reason_class(exc: BaseException) -> str:
    """The failure's class, from its exception type (KeyError before
    LookupError: it is one)."""
    if isinstance(exc, FileNotFoundError):
        return "codex-missing"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "hung"
    if isinstance(exc, RuntimeError):
        return "exit"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "unparseable"
    if isinstance(exc, LookupError):
        return "no-model"
    return "other"


def emit_fallback(family: str, cached: dict | None, exc: BaseException,
                  since: str = "none") -> None:
    """One `model-catalog` event per failed lookup, best effort: telemetry
    never changes the resolve's outcome. ``since`` is the family's last good
    lookup (`resolved_at`) as read before this lookup began, or "none": the
    outage this failure belongs to, which the Lane 1 tick keys on
    (sticky-wicket PATCH, harmonic-forge#1744)."""
    detail = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:DETAIL_MAX]
    now = _now()
    reason = reason_class(exc)
    # Preclose pass 1: the telemetry ts is cut to the second, so the precise
    # time rides in attrs (`event_at`) for the tick to compare against a
    # success's microsecond `resolved_at`, and the subject id carries the
    # reason and that precise time, so two failures in one second are two
    # events, never one deduplicated id.
    event_at = now.isoformat()
    event = {"ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "model-catalog",
             "actor": "hook:resolve_model",
             "event_type": "model-catalog.fallback" if cached else "model-catalog.unresolved",
             "subject_kind": "model-family", "subject_id": f"{family}|{reason}@{event_at}",
             "provenance": "manual",
             "attrs": {"family": family, "model_used": (cached or {}).get("model") or "",
                       "cache_age_s": _age_s(cached), "reason": reason,
                       "detail": detail, "event_at": event_at, "since": since}}
    try:
        telemetry = str(Path(__file__).resolve().parents[1] / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import emit as telemetry_emit  # noqa: PLC0415
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            print(f"resolve_model: telemetry rejected: {counts['rejected']}", file=sys.stderr)
    except Exception as error:  # noqa: BLE001 -- telemetry is best effort
        print(f"resolve_model: telemetry not written: {error}", file=sys.stderr)


def resolve_cli(family: str) -> tuple[str | None, str | None]:
    """The CLI's resolve: (model, stderr note). A success refreshes the cache;
    a failure falls back to the cached answer, or (None, reason) with none."""
    # Sticky-wicket PATCH: the outage a failure belongs to is the last good
    # lookup as it stood when this lookup began, read before resolve() runs,
    # so a lookup that hangs while another session succeeds stays in the
    # outage it started in. A cache missing the field stamps "none".
    since = (str((read_cache(family) or {}).get("resolved_at") or "none")
             if _cached_family(family) else "none")
    try:
        model = resolve(family)
    except Exception as exc:  # lister failure or no current model
        if not _cached_family(family):
            return None, f"resolve_model: cannot resolve {family!r}: {exc}"
        cached = read_cache(family)
        emit_fallback(family, cached, exc, since)
        if cached is None:
            return None, (f"resolve_model: cannot resolve {family!r}: {exc}; "
                          "no cached answer to fall back to")
        age = _age_s(cached)
        return cached["model"], (f"resolve_model: catalog lookup failed ({reason_class(exc)}: "
                                 f"{exc}); using cached {cached['model']} from "
                                 f"{'an unknown time' if age is None else f'{age} s'} ago")
    if _cached_family(family):
        write_cache(family, model)
    return model, None


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    if argv[0] == "--list":
        for family in FAMILIES:
            try:
                model = resolve(family)
            except Exception:  # one unresolvable family must not hide the rest
                model = "-"
            print(f"{family}\t{model}")
        return 0
    family = argv[0]
    if family not in FAMILIES:
        print(f"resolve_model: unknown family {family!r} "
              f"(known: {', '.join(FAMILIES)})", file=sys.stderr)
        return 2
    model, note = resolve_cli(family)
    if note:
        print(note, file=sys.stderr)
    if model is None:
        return 1
    print(model)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
