#!/usr/bin/env python3
"""Write the hook lists, and the rule registry's `wired_in`, from the piece manifests
(harmonic-forge#2204, piece 4b of harmonic-forge#2202).

    generate_lists.py [--root DIR]            write them (`mise run pieces-generate`)
    generate_lists.py [--root DIR] --check    print `stale: <file>` for each that differs
                                              from a fresh build, exit 1 on any, write nothing

The lane lists are what a lane launch wires (`tools/lane/lane_hookset.py`). The no-lane
lists hold what a plain session gets through a repo's settings: every hook of the lane
and repo lists that is not lane-only, and the permission rules. A hook wired only for
Codex, an agent or the user settings is not in them. A lane list cannot hold a `deny` rule.
A piece that no list could carry is refused, never dropped. No list says when a hook is
optional or what it `needs`: a reader takes that from the manifest.

Each command keeps the forge root's placeholder, so no file here holds a machine path:
the reader fills it in (`tools/lane/hookset_root.py`).

`wired_in` names the places a hook's registrations name, as a list. A script that is listed
as not a piece is wired nowhere, so its list is empty. A script that no manifest declares as
a hook (another repo's, or the status line) keeps the string typed for it, which nothing
here can check. Every hook table has a `wired_in`, and nothing else in the registry changes.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lane"))
import hookset_root
import pieces

LANE = {"core": "tools/lane/lane_hooks.json", "operator": "tools/lane/lane_hooks.operator.json"}
NO_LANE = {"core": "tools/registry/no_lane_hooks.json", "operator": "tools/registry/no_lane_hooks.operator.json"}
REGISTRY = "tools/rules/registry.toml"
#: The order of the events in every list. An event missing here is refused, never dropped.
EVENTS = ("PreToolUse", "PostToolUse", "PostToolBatch", "UserPromptSubmit", "Stop", "SessionStart",
          "PostToolUseFailure")
CODEX = ".codex/hooks.json"
#: A registration's `list` -> what `wired_in` calls it. `lane` is the file of the piece's side.
PLACES = {"repo": ".claude/settings.json", "agent": "agent-frontmatter", "codex": CODEX, "user": "user settings"}
#: One registry hook table, on one line.
WIRED_IN = re.compile(r'(\{[^{}\n]*\bscript = "([^"]+)"[^{}\n]*\bwired_in = )("[^"\n]*"|\[[^\]\n]*\])')


class Refused(Exception):
    """Nothing is written; the message says why."""


def _load(root: Path) -> dict[str, dict]:
    """side -> its manifest, all of them valid."""
    try:
        manifests = {path.name: pieces.load(root / "tools" / "registry" / path.name) for path in pieces.MANIFESTS}
    except pieces.ManifestError as exc:
        raise Refused(str(exc)) from exc
    if found := pieces.problems(manifests, root):
        raise Refused("\n".join(found))
    sides = {data["side"]: data for data in manifests.values()}
    if list(sides) != list(LANE):
        raise Refused(f"the manifests must be one of each side, in this order: {', '.join(LANE)}")
    return sides


def _hooks(data: dict) -> list[dict]:
    return [piece for piece in data["piece"] if piece["kind"] == "hook"]


def _names(hooks: Iterable[dict], field: str) -> list[str]:
    return [Path(piece["file"]).name for piece in hooks if piece.get(field)]


def _rules(data: dict, field: str) -> list[str]:
    return [rule for piece in data["piece"] for rule in piece.get(field, [])]


def _blocks(hooks: list[dict], lists: tuple[str, ...], refuses: Callable[[dict], bool]) -> dict[str, list[dict]]:
    """event -> its blocks: the registrations of each of `lists` in turn, by their order.
    Neighbors with the same matcher share a block. `refuses` says whether a PreToolUse
    hook that fails refuses the call."""
    rows = sorted(((lists.index(wiring.get("list", "lane")), wiring["order"], piece, wiring)
                   for piece in hooks for wiring in piece["wiring"] if wiring.get("list", "lane") in lists),
                  key=lambda row: row[:2])
    events: dict[str, list[dict]] = {}
    for _list, _order, piece, wiring in rows:
        event = wiring["event"]
        if event not in EVENTS:
            raise Refused(f"{piece['name']}: {event} has no place in the order of events (EVENTS)")
        form = hookset_root.GUARDED_COMMAND if wiring["guarded"] else hookset_root.PLAIN_COMMAND
        handler = {"type": "command", "command": form.replace("{script}", piece["file"])}
        if "timeout" in wiring:
            handler["timeout"] = wiring["timeout"]
        if event == "PreToolUse" and refuses(piece):
            handler["onFailure"] = "block"
        block = {"matcher": wiring["matcher"]} if "matcher" in wiring else {}
        blocks = events.setdefault(event, [])
        if not blocks or blocks[-1].get("matcher") != block.get("matcher"):
            blocks.append({**block, "hooks": []})
        blocks[-1]["hooks"].append(handler)
    return {event: events[event] for event in EVENTS if event in events}


def lane_list(side: str, data: dict) -> dict:
    """What a lane launch wires for this side: a PreToolUse hook that fails always refuses."""
    hooks = [piece for piece in _hooks(data) if any(w.get("list", "lane") == "lane" for w in piece.get("wiring", []))]
    top: dict = {"schema": 1}
    if side == "core":
        top |= {"disableAllHooks": False, "permissions": {"ask": _rules(data, "ask")}}
    top["lane_only"] = _names(hooks, "lane_only")
    if side == "operator":
        top["learning"] = _names(hooks, "learning")
    return {**top, "hooks": _blocks(hooks, ("lane",), lambda piece: True)}


def no_lane_list(side: str, data: dict) -> dict:
    """What a plain session gets for this side: only a protection that fails refuses."""
    for piece in data["piece"]:
        if "lane_only" in piece and any(wiring.get("list") == "repo" for wiring in piece.get("wiring", [])):
            raise Refused(f"{piece['name']}: `lane_only`, so no list can hold its registration in the repo list")
        if piece["kind"] == "permission" and (side != "core" or "lane_only" in piece or piece.get("learning")):
            raise Refused(f"{piece['name']}: only a core list holds permission rules, and for every session; "
                          "declare it in pieces.core.toml, without `lane_only` or `learning`")
        if side == "core" and piece["kind"] == "hook" and piece.get("learning"):
            raise Refused(f"{piece['name']}: only an operator list names learning hooks; "
                          "declare it in pieces.operator.toml")
    hooks = [piece for piece in _hooks(data) if "lane_only" not in piece
             and any(w.get("list", "lane") in ("lane", "repo") for w in piece.get("wiring", []))]
    top: dict = {"schema": 1}
    if side == "core":
        top["permissions"] = {"ask": _rules(data, "ask"), "deny": _rules(data, "deny")}
    else:
        top["learning"] = _names(hooks, "learning")
    return {**top, "hooks": _blocks(hooks, ("lane", "repo"), lambda piece: piece["level"] == "protection")}


def _places(manifests: dict[str, dict]) -> dict[str, list[str]]:
    """script path -> the places its registrations name."""
    found: dict[str, list[str]] = {}
    for side, data in manifests.items():
        for piece in _hooks(data):
            hookset_root.stored_paths(hookset_root.PLAIN_COMMAND.replace("{script}", piece["file"]))  # one spelling
            if piece["file"] in found:
                raise Refused(f"{piece['name']}: another hook piece has {piece['file']}; put its registrations in one")
            lists = {wiring.get("list", "lane") for wiring in piece.get("wiring", [])}
            places = {LANE[side] if name == "lane" else PLACES[name] for name in lists}
            if places and piece["codex"]:
                places.add(CODEX)
            found[piece["file"]] = sorted(places)
    return found


def registry_text(text: str, manifests: dict[str, dict]) -> str:
    """The rule registry with each `wired_in` the manifests can answer for."""
    places = _places(manifests)
    not_pieces = [entry["files"] for data in manifests.values() for entry in data.get("not_piece", [])]

    def value(script: str) -> list[str] | None:
        path = script if "/" in script else f"tools/hooks/{script}"
        if path in places:
            return places[path]
        return [] if any(fnmatch.fnmatchcase(path, files) for files in not_pieces) else None

    def rewritten(match: re.Match[str]) -> str:
        if "#" in text[text.rfind("\n", 0, match.start()) + 1:match.start(3)]:
            return match[0]  # a comment
        new = value(match[2])
        return match[0] if new is None else match[1] + json.dumps(new)

    out = WIRED_IN.sub(rewritten, text)
    # Read it back: every value asked for is there, and nothing else is different.
    expected = tomllib.loads(text)
    for rule in expected["rule"]:
        for hook in rule.get("hooks", []):
            if not isinstance(hook, dict):
                continue
            at, want = f"{REGISTRY}: {rule['id']}: {hook['script']}", value(hook["script"])
            if want is None and not isinstance(hook.get("wired_in"), str):
                raise Refused(f"{at}: no manifest declares this script as a hook. If it is another repo's, "
                              "or is no hook, give `wired_in` a string; "
                              "if the hook is gone, change or remove this table")
            if "wired_in" not in hook:
                raise Refused(f"{at}: no `wired_in`. Add `wired_in = []`, then run mise run pieces-generate")
            if want is not None:
                hook["wired_in"] = want
    got = tomllib.loads(out)
    if got != expected:
        wrong = [want["id"] for have, want in zip(got["rule"], expected["rule"]) if have != want]
        raise Refused(f"{REGISTRY}: {', '.join(wrong) or 'outside the rules'}: put each hook table on a line of its own, "
                      "`script` before `wired_in`, and no text like one anywhere else")
    return out


def build(root: Path) -> dict[str, str]:
    """file -> its text, built from the manifests under `root`."""
    manifests = _load(root)
    lists = {LANE[side]: lane_list(side, data) for side, data in manifests.items()}
    lists |= {NO_LANE[side]: no_lane_list(side, data) for side, data in manifests.items()}
    out = {file: json.dumps(data, indent=2) + "\n" for file, data in lists.items()}
    out[REGISTRY] = registry_text((root / REGISTRY).read_text(encoding="utf-8"), manifests)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=pieces.FORGE_ROOT,
                        help="the checkout to read and write (default: this one)")
    parser.add_argument("--check", action="store_true", help="name each file that is not a fresh build; write nothing")
    args = parser.parse_args(argv)
    try:
        built = build(args.root)
    except (Refused, OSError, ValueError) as exc:
        print(f"generate_lists: {exc}", file=sys.stderr)
        return 1
    stale = [file for file, text in built.items()
             if not (args.root / file).is_file() or (args.root / file).read_bytes() != text.encode("utf-8")]
    if args.check:
        for file in stale:
            print(f"stale: {file}")
        if stale:
            print("generate_lists: change the manifest, not the file; then run mise run pieces-generate, "
                  "mise run docs-generate, and commit the result", file=sys.stderr)
        return 1 if stale else 0
    for file in stale:
        (args.root / file).write_bytes(built[file].encode("utf-8"))
        print(f"wrote {file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
