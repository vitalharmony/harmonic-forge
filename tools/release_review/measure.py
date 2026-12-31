"""The release review's measurements, scripts only (harmonic-forge#1788).

Each function returns rows `{id, repo, kind, measurements, last_decision}`. An
input that is missing, times out or does not parse becomes
`{"unavailable": "<reason>"}`, never a zero. No agent and no network: every
subprocess goes through `run`, which the tests wrap.

Size analysis: one responsibility, turning each input into ledger rows. Every
kind shares `row`, `missing` and `run`, so a split would only add imports.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FORGE = Path(__file__).resolve().parents[2]
for _name in ("telemetry", "rules"):
    sys.path.insert(0, str(FORGE / "tools" / _name))
import emit
import query_rules

HOST = "host"
TIMEOUT_SECONDS = 120
SIDE_BY_SIDE = 4
STATE_RELPATH = Path(".claude") / "state"
#: The operator reads this state only through `/auto-ae status`.
CONTENTS_NOT_READ = "auto-ae"
OVER_NETWORK = "lists issues over the network"
NOT_FOUND = 127
REVIEWED, FORCED = "preclose.pass.completed", "preclose.force"
#: The store's first FORCE event is from this day (read 2026-12-29).
FORCE_EVENTS_BEGIN = datetime.datetime(2026, 10, 24, tzinfo=datetime.UTC)


def run(argv: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    """The one way this tool starts a program. A missing program is exit 127
    and a timeout exit 124, as a shell reports them."""
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace",
                              timeout=TIMEOUT_SECONDS, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"no answer in {TIMEOUT_SECONDS} s")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, NOT_FOUND, "", str(exc))


def unavailable(reason: str) -> dict:
    return {"unavailable": reason}


def row(kind: str, name: str, repo: str, measurements: dict) -> dict:
    return {"id": f"{kind}:{name}", "repo": repo, "kind": kind,
            "measurements": measurements, "last_decision": None}


def missing(kind: str, repo: str, reason: str) -> list[dict]:
    """The one row that stands for a whole kind."""
    return [row(kind, repo, repo, unavailable(reason))]


def parse_time(value: object) -> datetime.datetime | None:
    """An ISO time or an epoch number, as UTC."""
    try:
        if isinstance(value, str):
            when = datetime.datetime.fromisoformat(value)
            return when if when.tzinfo else when.replace(tzinfo=datetime.UTC)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.datetime.fromtimestamp(value, datetime.UTC)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def issues(repo: str, snapshot: Path, now: datetime.datetime) -> list[dict]:
    try:
        # An issue opened during a scan pushes another onto the next page too: the later read wins.
        items = {item["number"]: item for page in json.loads(snapshot.read_text(encoding="utf-8"))["pages"]
                 for item in page["items"]}
        rows = []
        for item in items.values():
            rows.append(row("issue", f"{repo}#{item['number']}", repo, {
                "days_since_update": (now - parse_time(item["updated_at"])).days,
                "milestone": (item.get("milestone") or {}).get("title"),
                "labels": sorted(label["name"] for label in item["labels"])}))
        return rows  # none is a result: preflight passed the scan as complete
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return missing("issue", repo, f"open-issues snapshot: {type(exc).__name__}: {exc}")


def _area(path: str) -> str:
    parts = path.split("/")[:-1]
    return "/".join(parts[:2 if parts[:1] == ["tools"] else 1]) or "."


def areas(repo: str, root: Path, commit: str) -> list[dict]:
    """Lines per area in `commit`, so an uncommitted edit counts nowhere.
    `git grep` leaves out binary files, symlinks and empty files, and reads
    which files are binary from the commit too, not from the folder."""
    counted = run(["git", f"--attr-source={commit}", "grep", "-I", "-z", "-c", "--no-color", "--no-recurse-submodules", "-e", "", commit], root)
    if counted.returncode not in (0, 1):  # 1: no text line in the commit
        return missing("area", repo, f"git grep: {counted.stderr.strip()}")
    totals: dict[str, list[int]] = {}
    for name, lines in re.findall(rf"{commit}:([^\0]+)\0(\d+)\n", counted.stdout):
        total = totals.setdefault(_area(name), [0, 0])
        total[0] += 1
        total[1] += int(lines)
    return [row("area", f"{repo}:{area}", repo, {"files": files, "lines": lines})
            for area, (files, lines) in sorted(totals.items())] or missing("area", repo, "no text files")


def _hook_fires() -> dict[str, int] | str:
    """Events per hook script, or why they cannot be counted."""
    parts = sorted((emit.store_root() / "events").glob("*/*/hook/*.jsonl"))
    if not parts:
        return "no hook events in the store (harmonic-forge#1782)"
    counts: dict[str, int] = {}
    for part in parts:
        try:
            for line in filter(str.strip, part.read_text(encoding="utf-8").splitlines()):
                actor = json.loads(line)["actor"]
                counts[actor] = counts.get(actor, 0) + 1
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return f"hook events {part}: {type(exc).__name__}: {exc}"
    return counts


def _places(value: object) -> list[str]:
    """The registry writes `wired_in` as a list, or as one comma-separated string."""
    return [place.strip() for place in value.split(",")] if isinstance(value, str) else list(value)


def rules(repo: str, root: Path) -> list[dict]:
    settings = [Path.home() / ".claude" / "settings.json", root / ".claude" / "settings.json",
                root / "tools" / "lane" / "lane_hooks.json"]
    unread, wired = [], set()
    for path in settings:
        try:
            json.loads(path.read_text(encoding="utf-8"))  # the helper reads a torn file as an empty one
            wired |= query_rules._scripts_in_settings(path).keys()
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            unread.append(f"{path} ({type(exc).__name__})")
    fires = _hook_fires()
    rows = []
    try:
        for entry in tomllib.loads((root / "tools/rules/registry.toml").read_text(encoding="utf-8"))["rule"]:
            if "hooks" not in entry:
                rows.append(row("rule", entry["id"], repo, unavailable("no hooks key in the registry")))
                continue
            # A binding is a table, or the script's path alone, which names no wiring.
            bound = [hook if isinstance(hook, dict) else {"script": hook} for hook in entry["hooks"]]
            scripts = sorted({Path(hook["script"]).name for hook in bound})
            rows.append(row("rule", entry["id"], repo, {
                "hooks": scripts,
                "wired_in": sorted({where for hook in bound for where in _places(hook.get("wired_in", []))}),
                "not_in_settings": (unavailable(f"cannot read {', '.join(unread)}") if unread
                                    else [s for s in scripts if s not in wired]),
                "fires": (unavailable(fires) if isinstance(fires, str)
                          else sum(fires.get(f"hook:{Path(s).stem}", 0) for s in scripts))}))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return missing("rule", repo, f"rule registry: {type(exc).__name__}: {exc}")
    return rows


def pins(repo: str, root: Path) -> list[dict]:
    try:
        tools = tomllib.loads((root / "mise.toml").read_text(encoding="utf-8")).get("tools", {}).items()
    except (OSError, ValueError, AttributeError) as exc:
        return missing("dependency", repo, f"mise.toml: {type(exc).__name__}: {exc}")
    return [row("dependency", name, repo, {  # an empty list would read as every pin removed
        "pinned": pin if isinstance(pin, str) else json.dumps(pin, sort_keys=True),
        "latest": unavailable("not read, no network")}) for name, pin in sorted(tools)
            ] or missing("dependency", repo, "mise.toml has no [tools] pins")


def clis(root: Path) -> list[dict]:
    """Each CLI's newest line in the update log. Never runs its `version_cmd`."""
    try:
        config = tomllib.loads((root / "tools/lane/cli_update.toml").read_text(encoding="utf-8"))
        log = Path(config["log"].replace("%h", str(Path.home())))
        newest = {}
        for line in log.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entry = json.loads(line)
                newest[entry["name"]] = entry
        return [row("dependency", cli["name"], HOST,
                    {"version": newest[cli["name"]].get("after"), "status": newest[cli["name"]]["status"],
                     "read_at": newest[cli["name"]]["ts"]} if cli["name"] in newest
                    else unavailable("no line in the update log")) for cli in config["cli"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return missing("dependency", HOST, f"CLI update log: {type(exc).__name__}: {exc}")


def _expired(document: object, now: datetime.datetime) -> int:
    """Records past their `expires_at` or `expires`, at any depth."""
    if isinstance(document, list):
        return sum(_expired(item, now) for item in document)
    if not isinstance(document, dict):
        return 0
    given = [document[key] for key in ("expires_at", "expires") if document.get(key) is not None][:1]
    when = [parse_time(value) for value in given]  # null is a record with no end
    if None in when:
        raise ValueError("an expiry that is no time")
    return sum(one <= now for one in when) + sum(_expired(v, now) for v in document.values())


def state(now: datetime.datetime) -> list[dict]:
    root = Path.home() / STATE_RELPATH
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        return missing("state", HOST, f"{type(exc).__name__}: {exc}")
    rows = []
    for entry in entries:
        files = size = expired = unread = 0
        unlisted: list[OSError] = []
        for path in sorted(Path(folder, name) for folder, _, names in os.walk(entry, onerror=unlisted.append)
                           for name in names) if entry.is_dir() else [entry]:
            try:
                if not path.is_file():
                    continue
                length = path.stat().st_size
            except OSError as exc:  # its folder cannot be entered, or it was removed under us
                unlisted.append(exc)
                continue
            files, size = files + 1, size + length
            try:
                # An empty file is a marker (record_provenance.py makes them), and holds no record.
                if length and path.suffix == ".json" and not entry.name.startswith(CONTENTS_NOT_READ):
                    expired += _expired(json.loads(path.read_text(encoding="utf-8")), now)
            except FileNotFoundError:  # removed under us: no longer an input
                continue
            except (OSError, ValueError):  # half written, or an expiry that is no time
                unread += 1
        if shut := [exc for exc in unlisted if not isinstance(exc, FileNotFoundError)]:
            rows.append(row("state", entry.name, HOST, unavailable(f"cannot read {shut[0]}")))
            continue
        rows.append(row("state", entry.name, HOST, {
            "files": files, "bytes": size, "unread": unread,
            "expired": (unavailable("read only through /auto-ae status")
                        if entry.name.startswith(CONTENTS_NOT_READ) else
                        unavailable(f"{unread} files could not be read") if unread else expired)}))
    return rows or missing("state", HOST, f"{root} is empty")


def reviews(repo: str, start: datetime.datetime, end: datetime.datetime) -> list[dict]:
    """The issues whose preclose review completed after `start` and up to
    `end`, and the share of them the operator closed out with a plain FORCE."""
    if start < FORCE_EVENTS_BEGIN:
        return missing("review", repo, f"FORCE events begin on {FORCE_EVENTS_BEGIN.date()}, after this range's start")
    first, last = (when.astimezone(datetime.UTC).strftime("%Y-%m") for when in (start, end))
    parts = [part for part in sorted((emit.store_root() / "events").glob("*/*/advisory/*.jsonl"))
             if first <= part.stem <= last]
    if not parts:
        return missing("review", repo, "the store holds no advisory events for this range")
    reviewed, forced = set(), set()
    try:
        for part in parts:
            for line in filter(str.strip, part.read_text(encoding="utf-8").splitlines()):
                event = json.loads(line)
                if event["event_type"] not in (REVIEWED, FORCED) or event["repo"].lower() != repo.lower():
                    continue
                if not start < parse_time(event["ts"]) <= end:
                    continue
                if event["event_type"] == REVIEWED:
                    reviewed.add(event["issue"])
                elif event["attrs"]["mode"] == "force" and event["attrs"]["outcome"] == "recorded":
                    forced.add(event["issue"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return missing("review", repo, f"advisory events: {type(exc).__name__}: {exc}")
    if not reviewed:
        return missing("review", repo, "no review completed in this range")
    plain = len(reviewed & forced)
    return [row("review", repo, repo, {"reviewed": len(reviewed), "plain_forced": plain,
                                       "plain_force_percent": round(100 * plain / len(reviewed))})]


#: name: (arguments, exit codes that mean "it ran", the count it prints, what
#: it prints when it did not measure). `{work}` is the run's own folder.
SCRIPTS: dict[str, tuple[list[str], set[int], str | None, str | None]] = {
    "detector_report": (["tools/telemetry/detector_report.py", "--out-dir", "{work}/detector-report"],
                        {0}, None, None),
    "llm_usage_report": (["tools/telemetry/llm_usage_report.py", "report"], {0}, None, None),
    "failure_store": (["tools/memory/failure_store.py", "--db", "{work}/failures.db", "build"],
                      {0}, r"(\d+) failures", None),
    "memory_lint": (["tools/memory/memory_lint.py"], {0}, r"(\d+|no) gating finding", None),
    "context_budget": (["tools/memory/context_budget.py", "--json", "--repo", "{root}"],
                       {0}, r'"total_bytes": (\d+)', None),
    "effects": (["tools/registry/effects.py", "validate"], {0, 1}, None, None),
    "check_rule_drift": (["tools/rules/check_rule_drift.py"], {0, 1}, r"drift: (\d+) failure", None),
    "check_cross_registry": (["tools/rules/check_cross_registry.py"], {0, 1}, r"(\d+) finding", "SKIPPED"),
    "sync_rules": (["sync_rules.py", "--verify", "--project", "{root}"], {0, 1}, None, None),
    "orphan_report": (["tools/gh/orphan_report.py"], {0}, None, "skipped"),
    "replay_harness": (["tools/precheck/replay_harness.py", "score", "--layers",
                        "tools/precheck/layersets/registry-v1.json"], {0, 4}, r"UNCOVERED: (\d+)", None),
}
NOT_RUN = ("repo_hygiene",)


def _script(name: str, root: Path, work: Path) -> dict:
    arguments, ran, count, not_measured = SCRIPTS[name]
    argv = [a.replace("{work}", str(work)).replace("{root}", str(root)) for a in arguments]
    if not (root / argv[0]).is_file():
        return unavailable(f"{argv[0]} is missing")
    done = run([sys.executable, *argv], root)
    text = done.stdout + done.stderr
    lines = [line for line in done.stderr.splitlines() if line.strip()] or ["no message"]
    # A Python traceback exits 1, which some of these scripts also use for "drift found".
    if done.returncode not in ran or "Traceback (most recent call last)" in done.stderr:
        return unavailable(f"exit {done.returncode}: {lines[-1].strip()}")
    if not_measured and not_measured in text:
        return unavailable(f"it did not measure: {text.strip().splitlines()[0]}")
    result: dict = {"exit": done.returncode}
    if count:
        match = re.search(count, text)
        if match:
            result["count"] = 0 if match.group(1) == "no" else int(match.group(1))
        elif done.returncode or ran == {0}:  # the exit code is a result all the same
            result["count"] = unavailable("its output holds no count")
        else:
            result["count"] = 0  # a drift check's clean line names no finding
    return result


def scripts(repo: str, root: Path, work: Path) -> list[dict]:
    with ThreadPoolExecutor(SIDE_BY_SIDE) as pool:
        results: Iterable[dict] = pool.map(lambda name: _script(name, root, work), SCRIPTS)
        rows = [row("script", name, repo, result) for name, result in zip(SCRIPTS, results)]
    return rows + [row("script", name, repo, unavailable(OVER_NETWORK)) for name in NOT_RUN]
