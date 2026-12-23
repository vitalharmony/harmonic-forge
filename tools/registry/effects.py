#!/usr/bin/env python3
"""The effect registry (harmonic-forge#1290): load, validate, extend, render.

`tools/registry/effects.toml` declares every script under `tools/gh` and
`tools/lane`: each tool's modes with their effect class (decision 2), and for
shared state or above the precheck, the guard or the gap (decisions 3 and 6);
the libraries and data files; and the outside-command table (decision 4). A
consuming repo adds its own scripts in `<repo>/.claude/effects.toml`, which
may hold `[[tool]]` and `[[library]]` entries only (decision 7).

Nothing here allows or denies a call: harmonic-forge#1291's gate
(tools/precheck/gate.py) is the runtime reader. This module reads local files
only and makes no external call; `options` runs each gated tool's local
`--help`. `load()` reads only the registry TOML and failure_classes.json:
citation contents (each cited file and its length, and each backstop line) are
checked by `validate` (harmonic-forge#1771, harmonic-forge#1827).

    effects.py validate [--repo-root DIR]   schema, citations and declarations
    effects.py inventory                    tools/gh/_preflight.py's table
    effects.py gaps                         the decision 6 gap list
    effects.py layerset                     tools/precheck/layersets/registry-v1.json
    effects.py options                      tools/precheck/tool_options.json (each gated tool's --help)
"""
from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import re
import shlex
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORGE_ROOT = HERE.parents[1]
BASE = HERE / "effects.toml"
EXTENSION = Path(".claude") / "effects.toml"
DESIGN_LAYER_SET = FORGE_ROOT / "tools" / "precheck" / "layersets" / "design-v1.json"
CLASSES_FILE = FORGE_ROOT / "tools" / "memory" / "failure_classes.json"
SCANNED_DIRS = ("tools/gh", "tools/lane")

sys.path.insert(0, str(FORGE_ROOT / "tools" / "hooks"))
import batch_auth  # noqa: E402
import deny_advisory_subagent_gh_writes as gh_hook  # noqa: E402

#: Decision 2's order. A mode that does two things takes the higher.
CLASSES = ("read", "local-write", "shared-state", "external-publish", "irreversible")
RANK = {name: index for index, name in enumerate(CLASSES)}
GATED = RANK["shared-state"]
GUARD_KINDS = ("hook", "operator-grant")
#: What a precheck's receipt key binds (harmonic-forge#1291 decision 4). An
#: empty list means #1291's 30-minute ceiling.
BINDS = ("head_sha", "origin_branch_sha", "origin_main_sha", "checks_file", "body_content", "args")
#: design-v1's `lint` and `provenance` layers bar these; the registry never claims them.
NEVER_CLAIMED = ("shell", "provenance")
READ_SHAPES = ("none", "gh-permitted", "flag-allowlist", "first-token")
RECOGNIZERS = {"classify_pr_merge": batch_auth.classify_pr_merge,
               "classify_issue_close": batch_auth.classify_issue_close}

TOP_KEYS = {"data", "tool", "library", "outside"}
EXTENSION_KEYS = {"tool", "library"}
TOOL_KEYS = {"path", "replay_tool", "wrapper", "alias_of", "mode", "note", "mise_tasks"}
MODE_KEYS = {"name", "match", "exact", "class", "cite", "note", "precheck", "guard_kind", "guard",
             "gap", "binds", "binds_cite", "duration_s", "guard_note", "validates",
             # harmonic-forge#1291: what the gate needs to tell a precheck from its real run.
             # harmonic-forge#1771: every precheck mode names the tool file holding its tool-side
             # require()/consume() call (backstop; a path since harmonic-forge#1847).
             "precheck_form", "bind_args", "prefix", "receipt_writer", "backstop",
             # harmonic-forge#1293 DJC 5: where the provenance check reads the body.
             "provenance",
             # harmonic-forge#1772: example argvs load() runs through resolve_mode/classify.
             "examples"}
#: harmonic-forge#1772: each a list of argv lists; `precheck` on a precheck mode only.
EXAMPLE_KEYS = {"match", "not_match", "precheck"}
#: harmonic-forge#1880: `exclude` names options that take a call out of the mode
#: (preclose's `--force`, which its grant guards instead of a receipt).
PRECHECK_FORM_KEYS = {"strip", "add", "add_at", "exclude"}
#: bind_args keys beyond BINDS: the directory git runs in for the origin binds.
BIND_ARG_EXTRA = ("git_dir",)
MISE_TASK_KEYS = {"task", "prefix"}
MISE_FILE = FORGE_ROOT / "mise.toml"
TOOL_OPTIONS_FILE = FORGE_ROOT / "tools" / "precheck" / "tool_options.json"
LIBRARY_KEYS = {"path", "sourced_by"}
OUTSIDE_KEYS = {"family", "programs", "match", "class", "read_shape", "flags", "first_token",
                "guard_kind", "guard", "gap", "guard_note", "replay_tool", "validates", "provenance"}
OUTSIDE_MATCH_KEYS = {"any_token", "adjacent", "recognizer"}
VALIDATES_KEYS = {"class", "cite"}
#: harmonic-forge#1293 DJC 5: a `provenance` declaration is one of these words
#: (no author body to check) or `{body = [flags]}` (the flags the body is read
#: from). harmonic-forge#1806 added the key as optional; harmonic-forge#1293
#: makes it required on every mode and outside family at external-publish or above.
PROVENANCE_WORDS = ("minted", "no-body", "operator-chat")
PROVENANCE_KEYS = {"body"}
PUBLISH = "external-publish"
CITE = re.compile(r"^[A-Za-z0-9_./-]+:(\d+)(?:-(\d+))?$")
#: harmonic-forge#1771: the call forms a precheck mode's backstop file must hold (harmonic-forge#1847).
BACKSTOP_CALLS = ("_preflight.require(", 'gate_receipt.py" consume', "gate_receipt.consume(")
#: harmonic-forge#1771 decision 31: a module-level `TOOL_PATH = "<path>"` binds a TOOL_PATH backstop.
TOOL_PATH_DEF = re.compile(r'TOOL_PATH\s*=\s*"([^"]*)"')
#: harmonic-forge#1771 decision 31: the call's first argument, which must be the
#: tool's exact path (or TOOL_PATH): the runtime resolves it by exact string.
BACKSTOP_ARG = re.compile(
    r"""(?:_preflight\.require|gate_receipt\.consume)\(\s*"""
    r"""(?:(?P<q>["'])(?P<path>[^"']+)(?P=q)|(?P<const>TOOL_PATH))\s*[,)]"""
    r"""|gate_receipt\.py["']?\s+consume\s+--tool\s+(?P<bash>\S+)\s""")
MAIN_BLOCK = re.compile(r"^if __name__ == ['\"]__main__['\"]", re.MULTILINE)


class RegistryError(ValueError):
    """The registry, or an extension of it, refuses."""


def failure_classes() -> tuple[set[str], set[str]]:
    data = json.loads(CLASSES_FILE.read_text(encoding="utf-8"))
    return set(data["versions"][str(data["current"])]), set(data["interim_tools"])


# --------------------------------------------------------------------------
# Load and validate.

def _text(value, where: str, field: str) -> str:
    # Every text field renders into a markdown table cell.
    if not isinstance(value, str) or not value.strip() or "|" in value or "\n" in value:
        raise RegistryError(f"{where}: {field} must be a non-empty one-line string with no '|'")
    return value


def _keys(table, allowed: set[str], where: str) -> dict:
    if not isinstance(table, dict):
        raise RegistryError(f"{where} must be a table")
    unknown = set(table) - allowed
    if unknown:
        raise RegistryError(f"{where}: unknown key(s) {sorted(unknown)}")
    return table


def _cite(value, where: str) -> str:
    """The `path:line` form only. load() runs this, so it reads no file
    (harmonic-forge#1827): the cited file's existence and length are
    cite_problems()'s, on the validate path."""
    if not (CITE.match(value) if isinstance(value, str) else None):
        raise RegistryError(f"{where}: citation {value!r} is not path:line or path:line-line")
    return value


def _backstop(mode: dict, where: str, tool_path: str) -> None:
    """harmonic-forge#1771: a precheck mode names its own tool file, which holds
    its tool-side _preflight.require or gate_receipt consume call. A path, not
    path:line (harmonic-forge#1847): a fixed line broke on any edit above the call.
    It reads no file: every runtime reader shares load(). The file's content
    is backstop_problems()'s, on the validate path."""
    if "backstop" not in mode:
        raise RegistryError(f"{where}: a precheck mode needs backstop, its own tool file, which holds "
                            "its tool-side _preflight.require or gate_receipt consume call (harmonic-forge#1771)")
    value = mode["backstop"]
    if value != tool_path:
        raise RegistryError(f"{where}: backstop {value!r} is not this mode's own tool file; write "
                            f'backstop = "{tool_path}", a path, not path:line (harmonic-forge#1847)')


def backstop_problems(registry: dict) -> None:
    """harmonic-forge#1771: each precheck mode's backstop file holds a
    BACKSTOP_CALLS call naming this tool: its path, or `TOOL_PATH` where the
    same file defines `TOOL_PATH = "<path>"`, as the call's first argument
    exactly. harmonic-forge#1847: any non-comment line of the file may hold it,
    so an edit that only moves the call does not refuse; a line whose stripped
    text starts with `#` never counts, nor does any text after a line's first
    `#`. One read of the file.
    Called by `effects.py validate` only (so `mise run precheck` and CI); a
    runtime reader never reads tool source for a backstop. Raises RegistryError."""
    for tool, mode in precheck_modes(registry):
        where = f"tool {tool['path']} ({mode['name']})"
        path = mode["backstop"]
        try:
            lines = (Path(tool["root"]) / path).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise RegistryError(f"{where}: backstop {path} names no file") from exc
        defined = any(m and m.group(1) == tool["path"] for m in map(TOOL_PATH_DEF.match, lines))
        # Preclose pass-1 survivor: a trailing `# …` copy of a removed call is
        # not code either, so each line is cut at its first `#` before matching.
        code = [line.split("#", 1)[0] for line in lines if not line.strip().startswith("#")]
        if not any(any(call in line for call in BACKSTOP_CALLS)
                   and any(m.group("path") == tool["path"] or m.group("bash") == tool["path"]
                           or (m.group("const") and defined) for m in BACKSTOP_ARG.finditer(line))
                   for line in code):
            raise RegistryError(f"{where}: backstop {path} holds no _preflight.require or gate_receipt "
                                f"consume call naming {tool['path']} "
                                "(its path, or TOOL_PATH defined to it in the same file)")


def cite_problems(registry: dict) -> None:
    """harmonic-forge#1827: each `cite`, `binds_cite`, `validates` cite and
    library `sourced_by` names a file, and its lines lie inside that file. A
    tool or library's cite resolves under its own root, then the forge root
    (an extension entry may cite forge files); an outside entry's under the
    forge root. Called by `effects.py validate` only (so `mise run precheck`
    and CI); a runtime reader never reads a cited file. Raises RegistryError."""
    forge = Path(registry["forge_root"])

    def roots(entry: dict) -> list[Path]:
        own = Path(entry["root"])
        return [own] if own == forge else [own, forge]

    def check(value: str, where: str, under: list[Path]) -> None:
        match = CITE.match(value)
        path = value.split(":", 1)[0]
        last = int(match.group(2) or match.group(1))
        for root in under:
            target = root / path
            if target.is_file():
                if int(match.group(1)) < 1 or last > _line_count(target):
                    raise RegistryError(f"{where}: citation {value} is past the end of {path}")
                return
        raise RegistryError(f"{where}: citation {value} names no file")

    tools = registry["tools"]
    for tool in tools:
        for mode in tool["modes"]:
            for value in mode["cite"]:
                check(value, f"tool {tool['path']} ({mode['name']})", roots(tool))
    for tool in tools:
        for mode in tool["modes"]:
            if "binds_cite" in mode:
                check(mode["binds_cite"], f"tool {tool['path']} ({mode['name']})", roots(tool))
    for tool in tools:
        for mode in tool["modes"]:
            for item in mode["validates"]:
                check(item["cite"], f"tool {tool['path']} ({mode['name']}) validates", roots(tool))
    for library in registry["libraries"]:
        if "sourced_by" in library:
            check(library["sourced_by"], f"library {library['path']}", roots(library))
    for entry in registry["outside"]:
        for item in entry["validates"]:
            check(item["cite"], f"outside {entry['family']} validates", [forge])


@functools.lru_cache(maxsize=None)
def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _replay_tools(entry: dict, where: str, interim: set[str]) -> list[str]:
    value = entry.get("replay_tool")
    if value is None:
        return []
    names = [value] if isinstance(value, str) else value
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise RegistryError(f"{where}: replay_tool must be a name or a list of names")
    unknown = [n for n in names if n not in interim]
    if unknown:
        raise RegistryError(f"{where}: replay_tool {unknown} is not in failure_classes.json interim_tools")
    return names


def _validates(entry: dict, where: str, classes: set[str]) -> list[dict]:
    value = entry.get("validates", [])
    if not isinstance(value, list):
        raise RegistryError(f"{where}: validates must be a list")
    out = []
    for item in value:
        _keys(item, VALIDATES_KEYS, f"{where} validates")
        klass = item.get("class")
        if klass not in classes or klass in NEVER_CLAIMED:
            raise RegistryError(f"{where}: validates class {klass!r} is unknown or never claimed here")
        if "cite" not in item:
            raise RegistryError(f"{where}: validates {klass} has no citation")
        out.append({"class": klass, "cite": _cite(item["cite"], f"{where} validates")})
    return out


def _guard_fields(entry: dict, where: str) -> None:
    if ("guard_kind" in entry) != ("guard" in entry):
        raise RegistryError(f"{where}: guard_kind and guard come together")
    if "guard_kind" in entry:
        if entry["guard_kind"] not in GUARD_KINDS:
            raise RegistryError(f"{where}: unknown guard_kind {entry['guard_kind']!r}")
        _text(entry["guard"], where, "guard")


def _mode(raw, where: str, classes: set[str], tool_path: str) -> dict:
    mode = dict(_keys(raw, MODE_KEYS, where))
    _text(mode.get("name"), where, "name")
    where = f"{where} ({mode['name']})"
    match = mode.get("match")
    if not isinstance(match, list) or not all(isinstance(t, str) and t for t in match):
        raise RegistryError(f"{where}: match must be a list of tokens")
    if not isinstance(mode.get("exact", False), bool):
        raise RegistryError(f"{where}: exact must be true or false")
    if mode.get("class") not in RANK:
        raise RegistryError(f"{where}: unknown class {mode.get('class')!r}")
    cites = mode.get("cite")
    if not isinstance(cites, list) or not cites:
        raise RegistryError(f"{where}: needs at least one citation")
    for cite in cites:
        _cite(cite, where)
    for field in ("note", "gap", "guard_note", "precheck"):
        if field in mode:
            _text(mode[field], where, field)
    _guard_fields(mode, where)
    has_gap, has_cover = "gap" in mode, "precheck" in mode or "guard" in mode
    if RANK[mode["class"]] >= GATED:
        # Decision 6: shared state or above names its precheck, its guard, or the gap.
        if has_gap == has_cover:
            raise RegistryError(f"{where}: shared state or above needs exactly one of precheck/guard or gap")
    elif has_gap or has_cover:
        raise RegistryError(f"{where}: a {mode['class']} mode takes no precheck, guard or gap")
    if "precheck" in mode:
        # Receipt binding: required, never defaulted.
        if "binds" not in mode:
            raise RegistryError(f"{where}: a precheck mode needs binds (an empty list is the 30-minute ceiling)")
        binds = mode["binds"]
        if not isinstance(binds, list) or any(b not in BINDS for b in binds):
            raise RegistryError(f"{where}: binds must be a list from {BINDS}")
        if binds and "binds_cite" not in mode:
            raise RegistryError(f"{where}: a non-empty binds needs binds_cite")
        if "binds_cite" in mode:
            _cite(mode["binds_cite"], where)
        _precheck_gate_fields(mode, where)
        _backstop(mode, where, tool_path)
    elif "binds" in mode or "binds_cite" in mode:
        raise RegistryError(f"{where}: binds belongs to a precheck mode")
    elif any(k in mode for k in ("precheck_form", "bind_args", "prefix", "receipt_writer", "backstop")):
        raise RegistryError(f"{where}: precheck_form, bind_args, prefix, receipt_writer and backstop "
                            "belong to a precheck mode")
    if "duration_s" in mode and (not isinstance(mode["duration_s"], int) or mode["duration_s"] <= 0):
        raise RegistryError(f"{where}: duration_s must be a positive integer")
    mode["validates"] = _validates(mode, where, classes)
    if mode["validates"] and has_gap:
        raise RegistryError(f"{where}: a gap validates nothing")
    _provenance(mode, where)
    # `examples` is shape-checked by _check_examples, never here: a malformed
    # example must not break the runtime registry (sticky-wicket PATCH, pass 2).
    return mode


def _examples_shape(mode: dict, where: str) -> dict:
    """harmonic-forge#1772: shape only. Each present key is a non-empty list
    of argv lists (an argv is a list of non-empty strings; `[]` is allowed).
    Resolution is _check_examples', after the whole registry has loaded."""
    examples = _keys(mode["examples"], EXAMPLE_KEYS, f"{where} examples")
    for key, argvs in examples.items():
        if (not isinstance(argvs, list) or not argvs
                or not all(isinstance(a, list) and all(isinstance(t, str) and t for t in a) for a in argvs)):
            raise RegistryError(f"{where}: examples.{key} must be a non-empty list of argv lists")
    if "precheck" in examples and "precheck" not in mode:
        raise RegistryError(f"{where}: examples.precheck belongs to a precheck mode")
    return {key: [list(a) for a in argvs] for key, argvs in examples.items()}


def _provenance(entry: dict, where: str) -> None:
    """harmonic-forge#1293 DJC 5: an external-publish (or higher) mode or
    outside family declares where its body is; a lower one declares nothing.
    harmonic-forge#1806 accepted an absent key so HRSE2 could declare first;
    a missing declaration now refuses, so a new publish mode cannot go unchecked."""
    if RANK[entry["class"]] < RANK[PUBLISH]:
        if "provenance" in entry:
            raise RegistryError(f"{where}: provenance belongs to an {PUBLISH} mode or above")
        return
    if "provenance" not in entry:
        raise RegistryError(f"{where}: an {PUBLISH} mode or above needs provenance "
                            f"({', '.join(PROVENANCE_WORDS)} or {{body = [flags]}}; harmonic-forge#1293)")
    value = entry["provenance"]
    if isinstance(value, str):
        if value not in PROVENANCE_WORDS:
            raise RegistryError(f"{where}: provenance {value!r} is not one of {PROVENANCE_WORDS} or a body table")
        return
    _keys(value, PROVENANCE_KEYS, f"{where} provenance")
    flags = value.get("body")
    if (not isinstance(flags, list) or not flags
            or not all(isinstance(f, str) and f.startswith("-") for f in flags)
            or len(set(flags)) != len(flags)):
        raise RegistryError(f"{where}: provenance body must be a non-empty list of distinct option flags")
    entry["provenance"] = {"body": list(flags)}


def _bind_value(value, where: str, name: str) -> None:
    values = value if isinstance(value, list) else [value]
    if not values or not all(isinstance(v, str) and v for v in values):
        raise RegistryError(f"{where}: bind_args.{name} must be a flag, '#N', 'cwd', 'main' or a list of flags")
    for v in values:
        if not (v.startswith("-") or re.fullmatch(r"#\d+", v) or v in ("cwd", "main")):
            raise RegistryError(f"{where}: bind_args.{name} value {v!r} is not a flag, '#N', 'cwd' or 'main'")


def _precheck_gate_fields(mode: dict, where: str) -> None:
    """harmonic-forge#1291: precheck_form, bind_args, prefix and receipt_writer
    are required on every precheck mode, never defaulted."""
    for field in ("precheck_form", "bind_args", "prefix", "receipt_writer"):
        if field not in mode:
            raise RegistryError(f"{where}: a precheck mode needs {field} (harmonic-forge#1291)")
    form = _keys(mode["precheck_form"], PRECHECK_FORM_KEYS, f"{where} precheck_form")
    strip, add = form.get("strip", []), form.get("add", [])
    exclude = form.get("exclude", [])
    for name, tokens in (("strip", strip), ("add", add), ("exclude", exclude)):
        if not isinstance(tokens, list) or not all(isinstance(t, str) and t.startswith("-") for t in tokens):
            raise RegistryError(f"{where}: precheck_form.{name} must be a list of option tokens")
    if not strip and not add:
        raise RegistryError(f"{where}: precheck_form needs a strip or an add token")
    if "add_at" in form and (not isinstance(form["add_at"], int) or form["add_at"] < 0 or not add):
        raise RegistryError(f"{where}: precheck_form.add_at is a non-negative position for an add token")
    form.setdefault("strip", [])
    form.setdefault("add", [])
    form.setdefault("exclude", [])
    bind_args = _keys(mode["bind_args"], set(BINDS) | set(BIND_ARG_EXTRA), f"{where} bind_args")
    if "args" in bind_args:
        raise RegistryError(f"{where}: bind_args never names args (the argv is always bound)")
    for name, value in bind_args.items():
        if name not in BIND_ARG_EXTRA and name not in mode["binds"]:
            raise RegistryError(f"{where}: bind_args.{name} is not in binds")
        _bind_value(value, where, name)
    missing = [b for b in mode["binds"] if b != "args" and b not in bind_args]
    if missing:
        raise RegistryError(f"{where}: bind_args names no input for {missing}")
    for field in ("prefix", "receipt_writer"):
        if not isinstance(mode[field], bool):
            raise RegistryError(f"{where}: {field} must be true or false")


def _mise_tasks(tool: dict, where: str) -> list[dict]:
    value = tool.get("mise_tasks", [])
    if not isinstance(value, list):
        raise RegistryError(f"{where}: mise_tasks must be a list")
    out = []
    for item in value:
        _keys(item, MISE_TASK_KEYS, f"{where} mise_tasks")
        task, prefix = item.get("task"), item.get("prefix", [])
        if not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", task or ""):
            raise RegistryError(f"{where}: mise_tasks task {task!r} is not a task name")
        if not isinstance(prefix, list) or not all(isinstance(t, str) and t for t in prefix):
            raise RegistryError(f"{where}: mise_tasks prefix must be a list of tokens")
        out.append({"task": task, "prefix": list(prefix)})
    return out


def _tool(raw, where: str, classes: set[str], interim: set[str]) -> dict:
    tool = dict(_keys(raw, TOOL_KEYS, where))
    path = tool.get("path")
    if not isinstance(path, str) or not path:
        raise RegistryError(f"{where}: needs a path")
    where = f"tool {path}"
    tool["replay_tools"] = _replay_tools(tool, where, interim)
    tool["mise_tasks"] = _mise_tasks(tool, where)
    if not isinstance(tool.get("wrapper", False), bool):
        raise RegistryError(f"{where}: wrapper must be true or false")
    if "alias_of" in tool:
        if "mode" in tool or tool["replay_tools"]:
            raise RegistryError(f"{where}: an alias has no modes or replay_tool of its own")
        tool["modes"] = []
        return tool
    raw_modes = tool.pop("mode", None)
    if not isinstance(raw_modes, list) or not raw_modes:
        raise RegistryError(f"{where}: needs at least one mode")
    tool["modes"] = [_mode(m, where, classes, path) for m in raw_modes]
    names = [m["name"] for m in tool["modes"]]
    if len(set(names)) != len(names):
        raise RegistryError(f"{where}: a mode name appears twice")
    for index, mode in enumerate(tool["modes"]):
        if not mode["match"] and index != len(tool["modes"]) - 1:
            raise RegistryError(f"{where}: mode {mode['name']!r} matches every call, so it must be last")
        if "precheck" in mode and (mode["precheck"] == mode["name"] or mode["precheck"] not in names):
            raise RegistryError(f"{where}: precheck {mode['precheck']!r} names no other mode of this tool")
    return tool


def _library(raw, where: str) -> dict:
    library = dict(_keys(raw, LIBRARY_KEYS, where))
    path = library.get("path")
    if not isinstance(path, str) or not path:
        raise RegistryError(f"{where}: needs a path")
    if path.endswith(".sh"):
        if "sourced_by" not in library:
            raise RegistryError(f"library {path}: a .sh library names one source site (sourced_by)")
        _cite(library["sourced_by"], f"library {path}")
    elif "sourced_by" in library:
        raise RegistryError(f"library {path}: sourced_by is for .sh libraries")
    return library


def _outside(raw, where: str, classes: set[str], interim: set[str]) -> dict:
    entry = dict(_keys(raw, OUTSIDE_KEYS, where))
    _text(entry.get("family"), where, "family")
    where = f"outside {entry['family']}"
    programs = entry.get("programs")
    if not isinstance(programs, list) or not programs or not all(isinstance(p, str) and p for p in programs):
        raise RegistryError(f"{where}: needs programs")
    if entry.get("class") not in RANK or RANK[entry["class"]] < GATED:
        raise RegistryError(f"{where}: an outside family's class is shared state or above")
    if "match" in entry:
        match = _keys(entry["match"], OUTSIDE_MATCH_KEYS, f"{where} match")
        if not match:
            raise RegistryError(f"{where}: an empty match")
        if "any_token" in match and not isinstance(match["any_token"], str):
            raise RegistryError(f"{where}: any_token is one token")
        if "adjacent" in match and (not isinstance(match["adjacent"], list) or len(match["adjacent"]) != 2):
            raise RegistryError(f"{where}: adjacent is a pair of tokens")
        if "recognizer" in match and match["recognizer"] not in RECOGNIZERS:
            raise RegistryError(f"{where}: unknown recognizer {match['recognizer']!r}")
    shape = entry.get("read_shape")
    if shape not in READ_SHAPES:
        raise RegistryError(f"{where}: unknown read_shape {shape!r}")
    if shape == "flag-allowlist":
        flags = entry.get("flags")
        if not isinstance(flags, dict) or set(flags) != set(programs):
            raise RegistryError(f"{where}: flag-allowlist needs flags for each program")
        for program, lists in flags.items():
            _keys(lists, {"no_value", "with_value"}, f"{where} flags.{program}")
            if not all(isinstance(lists.get(k), list) for k in ("no_value", "with_value")):
                raise RegistryError(f"{where}: flags.{program} needs no_value and with_value lists")
    elif "flags" in entry:
        raise RegistryError(f"{where}: flags belong to flag-allowlist")
    if shape == "first-token":
        if not isinstance(entry.get("first_token"), list) or not entry["first_token"]:
            raise RegistryError(f"{where}: first-token needs its list")
    elif "first_token" in entry:
        raise RegistryError(f"{where}: first_token belongs to first-token")
    for field in ("gap", "guard_note"):
        if field in entry:
            _text(entry[field], where, field)
    _guard_fields(entry, where)
    if ("gap" in entry) == ("guard" in entry):
        raise RegistryError(f"{where}: needs exactly one of guard or gap")
    entry["replay_tools"] = _replay_tools(entry, where, interim)
    entry["validates"] = _validates(entry, where, classes)
    if entry["validates"] and "gap" in entry:
        raise RegistryError(f"{where}: a gap validates nothing")
    _provenance(entry, where)
    return entry


def _parse(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RegistryError(f"{path} is unreadable: {exc}") from exc


def load(repo_root: Path | str | None = None, *, base: Path = BASE, forge_root: Path = FORGE_ROOT,
         check_examples: bool = True) -> dict:
    """The forge base, plus `<repo_root>/.claude/effects.toml` when present.
    An extension adds `[[tool]]` and `[[library]]` entries; redefining a forge
    path, or any other table, refuses. With `check_examples` (the default),
    every mode's `examples` is run through resolve_mode/classify
    (harmonic-forge#1772). tool_options() loads without it, because classify
    reads the tool_options.json it rebuilds; so does the runtime
    gate_receipt.registry() the hook and every backstop share (preclose
    pass 1, S2). `validate` and the tests keep the default."""
    classes, interim = failure_classes()
    data = _parse(Path(base))
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise RegistryError(f"{base}: unknown table(s) {sorted(unknown)}")
    registry = {
        "forge_root": str(forge_root),
        "data": list(data.get("data", [])),
        "tools": [dict(_tool(t, "tool", classes, interim), root=str(forge_root))
                  for t in data.get("tool", [])],
        "libraries": [dict(_library(lib, "library"), root=str(forge_root))
                      for lib in data.get("library", [])],
        "outside": [_outside(o, "outside", classes, interim) for o in data.get("outside", [])],
    }
    if not all(isinstance(p, str) and p for p in registry["data"]):
        raise RegistryError(f"{base}: data is a list of paths")
    if repo_root is not None:
        ext_path = Path(repo_root) / EXTENSION
        if ext_path.is_file():
            ext = _parse(ext_path)
            extra = set(ext) - EXTENSION_KEYS
            if extra:
                raise RegistryError(f"{ext_path}: an extension holds [[tool]] and [[library]] only, "
                                    f"not {sorted(extra)}")
            registry["tools"] += [dict(_tool(t, "tool", classes, interim), root=str(repo_root))
                                  for t in ext.get("tool", [])]
            registry["libraries"] += [dict(_library(lib, "library"), root=str(repo_root))
                                      for lib in ext.get("library", [])]
    _check_unique(registry)
    if check_examples:
        _check_examples(registry)
    return registry


def _check_examples(registry: dict) -> None:
    """harmonic-forge#1772: run every mode's examples through the two
    resolvers the gate uses. A plain or exact mode is tested by resolve_mode
    identity. A precheck mode is tested by gate_receipt.classify, plus a
    resolve_mode landing on a mode of the same class (lanes-claude `launch`
    has `match = []` and is last, so resolve_mode never returns it by name).
    Neither resolver changes. Raises RegistryError naming tool, mode and argv."""
    pending = [(t, m) for t in registry["tools"] if "alias_of" not in t
               for m in t["modes"] if "examples" in m]
    if not pending:
        return
    for tool, mode in pending:
        mode["examples"] = _examples_shape(mode, f"tool {tool['path']} ({mode['name']})")
    if str(FORGE_ROOT / "tools" / "precheck") not in sys.path:
        sys.path.insert(0, str(FORGE_ROOT / "tools" / "precheck"))
    import gate_receipt  # noqa: PLC0415 - lazy: gate_receipt imports effects inside functions
    try:
        gate_receipt.tool_options()
    except (OSError, ValueError) as exc:
        raise RegistryError(f"{TOOL_OPTIONS_FILE} is unreadable: {exc} "
                            "(run `python3 tools/registry/effects.py options`)") from exc
    for tool, mode in pending:
        precheck = "precheck" in mode
        for key, argvs in mode["examples"].items():
            for argv in argvs:
                problem = _example_problem(registry, gate_receipt, tool, mode, precheck, key, argv)
                if problem:
                    raise RegistryError(f"tool {tool['path']} ({mode['name']}): {key} example {argv!r} "
                                        f"{problem}")


def _example_problem(registry: dict, gate_receipt, tool: dict, mode: dict, precheck: bool,
                     key: str, argv: list[str]) -> str | None:
    def named(found):
        return None if found is None else (found[0]["name"], found[1])

    if not precheck:
        resolved = resolve_mode(registry, tool["path"], argv)
        if key == "match" and resolved["name"] != mode["name"]:
            return f"resolves to {resolved['name']!r}, not this mode"
        if key == "not_match" and resolved["name"] == mode["name"]:
            return "resolves to this mode"
        return None
    found = named(gate_receipt.classify(tool, argv))
    if key == "match":
        if found != (mode["name"], True):
            return f"classifies as {found!r}, not this mode's real run"
        resolved = resolve_mode(registry, tool["path"], argv)
        if resolved["class"] != mode["class"]:
            return f"resolves to {resolved['name']!r} ({resolved['class']}), not this mode's class {mode['class']}"
    elif key == "precheck":
        if found != (mode["name"], False):
            return f"classifies as {found!r}, not this mode's precheck form"
    elif found == (mode["name"], True):
        return "classifies as this mode's real run"
    return None


def examples_missing(registry: dict) -> list[str]:
    """harmonic-forge#1772: each forge precheck or exact mode without its
    examples (`match` and `not_match`, and `precheck` on a precheck mode).
    Forge base only: fixtures and consuming-repo extensions are exempt.
    Called by `effects.py validate` with the forge root."""
    problems = []
    for tool in registry["tools"]:
        if tool["root"] != str(FORGE_ROOT):
            continue
        for mode in tool["modes"]:
            precheck = "precheck" in mode
            if not precheck and not mode.get("exact"):
                continue
            needed = ("match", "not_match", "precheck") if precheck else ("match", "not_match")
            missing = [k for k in needed if k not in mode.get("examples", {})]
            if missing:
                problems.append(f"tool {tool['path']} ({mode['name']}): a {'precheck' if precheck else 'exact'} "
                                f"mode needs examples {missing} (harmonic-forge#1772)")
    return problems


def _check_unique(registry: dict) -> None:
    seen: set[str] = set()
    for path in ([t["path"] for t in registry["tools"]] + [lib["path"] for lib in registry["libraries"]]
                 + registry["data"]):
        if path in seen:
            raise RegistryError(f"{path} is declared twice (an extension may not redefine a forge entry)")
        seen.add(path)
    tools = {t["path"] for t in registry["tools"]}
    for tool in registry["tools"]:
        if "alias_of" in tool and (tool["alias_of"] not in tools or tool["alias_of"] == tool["path"]):
            raise RegistryError(f"tool {tool['path']}: alias_of names no other tool")


# --------------------------------------------------------------------------
# Declarations (decision 4): every script is a tool, a library or data.

def _scripts(root: Path, dirs=SCANNED_DIRS) -> list[str]:
    found = []
    for directory in dirs:
        base = root / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(root)
            parts = rel.parts
            if (not path.is_file() or any(p.startswith(".") or p in ("__pycache__", "testdata") for p in parts)
                    or path.name.startswith("test_") or path.name in ("README.md", "conftest.py")
                    or path.suffix == ".pyc"):
                continue
            found.append(rel.as_posix())
    return found


def declaration_problems(registry: dict, root: Path = FORGE_ROOT, dirs=SCANNED_DIRS) -> list[str]:
    """Each undeclared script, each declared path that is missing, each
    library that is really a tool (a `__main__` block, or extensionless), and
    cite_problems()'s first stale cite anywhere in the registry: a consuming
    repo's CI that reads the registry only through load() and this call
    (HRSE2 scripts/test_effects_extension.py) keeps its cite check
    (harmonic-forge#1827). `effects.py validate` runs cite_problems() first
    and exits 2 on a stale cite, so it never reaches this second report."""
    root = Path(root)
    data = set(registry["data"]) if str(root) == registry["forge_root"] else set()
    declared = ({t["path"] for t in registry["tools"] if t["root"] == str(root)}
                | {lib["path"] for lib in registry["libraries"] if lib["root"] == str(root)}
                | data)
    problems = [f"undeclared script: {p}" for p in _scripts(root, dirs) if p not in declared]
    for entry in registry["tools"] + registry["libraries"]:
        if entry["root"] == str(root) and not (root / entry["path"]).is_file():
            problems.append(f"declared but missing: {entry['path']}")
    for path in sorted(data):
        if not (root / path).is_file():
            problems.append(f"declared but missing: {path}")
    for library in registry["libraries"]:
        if library["root"] != str(root):
            continue
        path = root / library["path"]
        if not path.suffix:
            problems.append(f"library {library['path']} is extensionless, so it is run as a command: a tool")
        elif path.suffix == ".py" and path.is_file() and MAIN_BLOCK.search(path.read_text(encoding="utf-8")):
            problems.append(f"library {library['path']} has a __main__ block: a tool")
    try:
        cite_problems(registry)
    except RegistryError as exc:
        problems.append(str(exc))
    return problems


# --------------------------------------------------------------------------
# Modes (decision 3).

def find_tool(registry: dict, path: str) -> dict:
    for tool in registry["tools"]:
        if tool["path"] == path:
            return next(t for t in registry["tools"] if t["path"] == tool["alias_of"]) \
                if "alias_of" in tool else tool
    raise KeyError(path)


def resolve_mode(registry: dict, path: str, argv: list[str]) -> dict:
    """An exact form or the ceiling, never parsed in between: a mode declared
    `exact = true` is returned only when argv equals its `match` exactly;
    every other call resolves to the tool's highest-class mode (decision 3),
    wrappers included. argv is never searched for tokens, so no option value,
    abbreviation or argument order can lower a call's class."""
    tool = find_tool(registry, path)
    for mode in tool["modes"]:
        if mode.get("exact") and list(argv) == mode["match"]:
            return mode
    top = max(RANK[m["class"]] for m in tool["modes"])
    return next(m for m in tool["modes"] if RANK[m["class"]] == top)


# --------------------------------------------------------------------------
# Outside commands (decision 4), fail-closed.

@dataclasses.dataclass(frozen=True)
class Outside:
    family: str
    klass: str
    read: bool
    guard_kind: str | None
    guard: str | None
    gap: str | None


def _verdict(entry: dict, read: bool) -> Outside:
    return Outside(entry["family"], "read" if read else entry["class"], read,
                   entry.get("guard_kind"), entry.get("guard"), entry.get("gap"))


def _strip(tokens: list[str]) -> list[str]:
    while True:
        tokens = gh_hook._resolve_wrapper_prefix(list(tokens))
        if tokens and Path(tokens[0]).name == "gha":
            tokens = ["gh", *tokens[2:]] if len(tokens) >= 2 else []
            continue
        return tokens


def _family_matches(entry: dict, tokens: list[str]) -> bool:
    match = entry.get("match")
    if match is None:
        return True
    rest = tokens[1:]
    if "any_token" in match and match["any_token"] in rest:
        return True
    pair = match.get("adjacent")
    if pair and any(rest[i:i + 2] == pair for i in range(len(rest) - 1)):
        return True
    recognizer = match.get("recognizer")
    return bool(recognizer and RECOGNIZERS[recognizer](list(tokens)) is not None)


def _flag_read(args: list[str], flags: dict) -> bool:
    no_value, with_value = set(flags["no_value"]), set(flags["with_value"])
    positional, index = 0, 0
    while index < len(args):
        token = args[index]
        if not token.startswith("-"):
            positional += 1
        elif token in no_value:
            pass
        elif token in with_value:
            if index + 1 >= len(args):
                return False
            index += 1
        elif token.startswith("--") and "=" in token and token.split("=", 1)[0] in with_value:
            pass
        elif (not token.startswith("--") and len(token) > 2
              and all(f"-{letter}" in no_value for letter in token[1:])):
            pass  # a short cluster of listed no-value flags only
        else:
            return False  # any flag off the list, known to the program or not
        index += 1
    return positional == 1


def _is_read(entry: dict, tokens: list[str]) -> bool:
    shape, program = entry["read_shape"], Path(tokens[0]).name
    if shape == "gh-permitted":
        return gh_hook._gh_permitted(tokens[1:])
    if shape == "flag-allowlist":
        return _flag_read(tokens[1:], entry["flags"][program])
    if shape == "first-token":
        return len(tokens) > 1 and tokens[1] in entry["first_token"]
    return False


def _write_entry(registry: dict, program: str) -> dict:
    """The family a program's name inside a shell-escape token falls to: the
    program's highest-class family, so `bash -c '... gh ...'` is never classed
    below a merge it may hold (fail-closed; the cost is that every gh call
    inside a shell escape is classed as `gh pr merge`)."""
    entries = [e for e in registry["outside"] if program in e["programs"]]
    top = max(RANK[e["class"]] for e in entries)
    return next(e for e in entries if RANK[e["class"]] == top)


#: Wrappers that exec `gh` (`tools/gh/gha` execs `gh-as`, which execs gh):
#: wherever a program name is read, they count as `gh`.
GH_ALIASES = ("gha", "gh-as")


def _program_name(token: str) -> str:
    name = Path(token).name
    return "gh" if name in GH_ALIASES else name


def _highest_later(tokens: list[str], registry: dict) -> Outside | None:
    programs = {p for e in registry["outside"] for p in e["programs"]}
    candidates: list[Outside] = []
    for index, token in enumerate(tokens):
        name = _program_name(token)
        if name in gh_hook._SHELL_ESCAPE_COMMANDS:
            found = classify_outside(tokens[index:], registry)
            if found is not None:
                candidates.append(found)
        elif name in programs:
            candidates.append(_verdict(_write_entry(registry, name), read=False))
    if not candidates:
        return None
    top = max(RANK[c.klass] for c in candidates)
    return next(c for c in candidates if RANK[c.klass] == top)


def classify_outside(argv: list[str], registry: dict | None = None) -> Outside | None:
    """Class one command segment's tokens, or None when no family applies
    (ungated). A known leading program is classed by its family; behind an
    unknown one, no position is trusted: every later token naming a family or
    shell-escape program is a candidate and the highest class among them is
    returned. Reads no grant."""
    registry = registry if registry is not None else load()
    tokens = _strip(list(argv))
    if not tokens:
        return None
    program = Path(tokens[0]).name
    if program in gh_hook._SHELL_ESCAPE_COMMANDS:
        candidates: list[Outside] = []
        inner = [tokens[1:]]
        for token in tokens[1:]:
            try:
                inner.append(shlex.split(token))
            except ValueError:
                pass
        for segment in inner:
            found = classify_outside(segment, registry) if segment else None
            if found is not None:
                candidates.append(found)
        programs = {p for e in registry["outside"] for p in e["programs"]}
        for name in sorted(programs | set(GH_ALIASES)):
            if any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", t) for t in tokens[1:]):
                family = "gh" if name in GH_ALIASES else name
                candidates.append(_verdict(_write_entry(registry, family), read=False))
        if not candidates:
            return None
        top = max(RANK[c.klass] for c in candidates)
        return next(c for c in candidates if RANK[c.klass] == top)
    for entry in registry["outside"]:
        if program in entry["programs"] and _family_matches(entry, tokens):
            return _verdict(entry, _is_read(entry, tokens))
    if program in {p for e in registry["outside"] for p in e["programs"]}:
        return None
    # An unknown leading program (`timeout 60 …`, `nice …`, `env -u X …`):
    # every later token naming a family or shell-escape program is a
    # candidate, and the highest class among them wins (fail-closed).
    return _highest_later(tokens[1:], registry)


# --------------------------------------------------------------------------
# Renderings.

def _cover(entry: dict) -> str:
    parts = []
    if "precheck" in entry:
        parts.append(f"precheck: `{entry['precheck']}`")
    if "guard" in entry:
        parts.append(f"guard ({entry['guard_kind'].replace('-', ' ')}): {entry['guard']}")
    if "gap" in entry:
        parts.append(f"gap: {entry['gap']}")
    return "; ".join(parts)


def _gated_rows(registry: dict):
    for tool in registry["tools"]:
        for mode in tool["modes"]:
            if RANK[mode["class"]] >= GATED:
                yield f"`{Path(tool['path']).name}`", mode["name"], mode
    for entry in registry["outside"]:
        yield f"`{entry['family']}`", "outside command", entry


def inventory(registry: dict | None = None) -> str:
    """tools/gh/_preflight.py's table: every shared-state-or-above mode and
    outside family, with its precheck, guard or gap."""
    registry = registry if registry is not None else load()
    lines = ["| Tool | Mode | Class | Precheck, guard or gap |", "|---|---|---|---|"]
    for name, mode_name, entry in _gated_rows(registry):
        lines.append(f"| {name} | {mode_name} | {entry['class']} | {_cover(entry)} |")
    return "\n".join(lines)


def gaps(registry: dict | None = None) -> str:
    """The decision 6 gap list: each gated mode and family with neither a
    precheck nor a guard."""
    registry = registry if registry is not None else load()
    lines = ["| Tool or family | Mode | Class | Gap |", "|---|---|---|---|"]
    for name, mode_name, entry in _gated_rows(registry):
        if "gap" in entry:
            lines.append(f"| {name} | {mode_name} | {entry['class']} | {entry['gap']} |")
    return "\n".join(lines)


def claims(registry: dict) -> list[tuple[str, str, str]]:
    """`(replay_tool, class, cite)` for every cited validates class."""
    out = []
    entries = [m | {"replay_tools": t["replay_tools"]} for t in registry["tools"] for m in t["modes"]]
    for entry in entries + registry["outside"]:
        for tool in entry["replay_tools"]:
            for item in entry["validates"]:
                out.append((tool, item["class"], item["cite"]))
    return out


def gated_replay_tools(registry: dict) -> list[str]:
    """The replay-tool aliases of every registered mode (and outside family) at
    shared state or above, claimed or not (harmonic-forge#1291): the registry
    bar's scope. Claims never narrow it, or an unclaimed tool's slips would drop
    out and the bar would hold by definition."""
    scope = {name for t in registry["tools"] for m in t["modes"] if RANK[m["class"]] >= GATED
             for name in t["replay_tools"]}
    scope |= {name for o in registry["outside"] if RANK[o["class"]] >= GATED for name in o["replay_tools"]}
    return sorted(scope)


def gated_modes_without_alias(registry: dict) -> list[str]:
    """`path mode` for each gated mode whose tool has no replay alias: modes the
    tools-scoped bar cannot see (README disclosure)."""
    out = [f"{t['path']} {m['name']}" for t in registry["tools"] for m in t["modes"]
           if RANK[m["class"]] >= GATED and not t["replay_tools"]]
    out += [f"outside {o['family']}" for o in registry["outside"]
            if RANK[o["class"]] >= GATED and not o["replay_tools"]]
    return out


def layerset(registry: dict | None = None, design: Path = DESIGN_LAYER_SET) -> dict:
    """One `registry` layer: validated claims only, design-v1's gate bar scoped
    to the gated modes' replay tools."""
    registry = registry if registry is not None else load()
    gate = next(layer for layer in json.loads(design.read_text(encoding="utf-8"))["layers"]
                if layer["name"] == "gate")
    claimed = sorted({f"{tool}|{klass}" for tool, klass, cite in claims(registry)
                      if cite and klass not in NEVER_CLAIMED})
    bar = json.loads(json.dumps(gate["bar"]))
    bar["replay"]["tools"] = gated_replay_tools(registry)
    return {"name": "registry", "claims": claimed, "claims_basis": "validated", "module": "../gate.py",
            "bar": bar}


#: harmonic-forge#1293 DJC 1(d): the provenance layer's refusals the command
#: sample may hold. 0, DJC 1(d)'s original bar: the step records and never
#: denies (the R1 reforge), so its harness layer refuses nothing. The posts
#: bar (DJC 1(b)) moved to the follow-up with the posts join (handoff
#: amendment item 6): this layer adds no bar key.
PROVENANCE_SAMPLE_MAX = 0


def provenance_covered_tools(registry: dict) -> list[str]:
    """The replay-tool aliases of every mode and outside family whose body the
    provenance check reads (`provenance = {body = [...]}`): the provenance
    layer's claims and its replay bar's scope (DJC 1(a)). A minted, no-body or
    operator-chat declaration covers nothing, so its slips stay UNCOVERED."""
    scope = {name for t in registry["tools"] for m in t["modes"]
             if isinstance(m.get("provenance"), dict) for name in t["replay_tools"]}
    scope |= {name for o in registry["outside"] if isinstance(o.get("provenance"), dict)
              for name in o["replay_tools"]}
    return sorted(scope)


def provenance_layer(registry: dict | None = None, design: Path = DESIGN_LAYER_SET) -> dict:
    """The provenance layer (harmonic-forge#1293): design-v1's provenance bar,
    its claims generated per covered tool (never `*|provenance`, which would
    hand it every provenance slip and hold by definition), the module, and the
    command-sample bar."""
    registry = registry if registry is not None else load()
    layer = next(layer for layer in json.loads(design.read_text(encoding="utf-8"))["layers"]
                 if layer["name"] == "provenance")
    tools = provenance_covered_tools(registry)
    bar = json.loads(json.dumps(layer["bar"]))
    bar["replay"]["tools"] = tools
    bar["sample_max_refusals"] = PROVENANCE_SAMPLE_MAX
    return {"name": "provenance", "claims": [f"{tool}|provenance" for tool in tools],
            "claims_basis": "validated", "module": "../provenance.py", "bar": bar}


def layer_set_document(registry: dict | None = None, design: Path = DESIGN_LAYER_SET) -> str:
    """registry-v1.json: design-v1 with its gate layer replaced, at the same
    index, by the registry layer, and its provenance layer by the generated
    one (harmonic-forge#1293)."""
    registry = registry if registry is not None else load()
    document = json.loads(design.read_text(encoding="utf-8"))
    index = next(i for i, layer in enumerate(document["layers"]) if layer["name"] == "gate")
    document["layers"][index] = layerset(registry, design)
    index = next(i for i, layer in enumerate(document["layers"]) if layer["name"] == "provenance")
    document["layers"][index] = provenance_layer(registry, design)
    return json.dumps(document, indent=2) + "\n"


# --------------------------------------------------------------------------
# harmonic-forge#1291: the gate's inputs the registry vouches for.

def precheck_modes(registry: dict):
    """(tool, mode) for every precheck mode, in declaration order."""
    for tool in registry["tools"]:
        for mode in tool["modes"]:
            if "precheck" in mode:
                yield tool, mode


def mise_problems(registry: dict, mise_file: Path = MISE_FILE) -> list[str]:
    """Each `mise_tasks` entry whose `[tasks.<name>]` run line does not name
    the tool's path (and its prefix tokens), so the mapping cannot drift."""
    if not any(t["mise_tasks"] for t in registry["tools"]):
        return []
    try:
        tasks = _parse(Path(mise_file)).get("tasks", {})
    except RegistryError as exc:
        return [str(exc)]
    problems = []
    for tool in registry["tools"]:
        for entry in tool["mise_tasks"]:
            run = (tasks.get(entry["task"]) or {}).get("run")
            text = "\n".join(run) if isinstance(run, list) else str(run or "")
            if tool["path"] not in text:
                problems.append(f"mise task {entry['task']} does not run {tool['path']}")
            elif entry["prefix"] and " ".join(entry["prefix"]) not in text:
                problems.append(f"mise task {entry['task']} does not pass {' '.join(entry['prefix'])}")
    return problems


_OPTION = re.compile(r"(?<![\w-])(--?[A-Za-z][\w-]*)")


def _help_options(argv: list[str]) -> list[str]:
    import subprocess  # noqa: PLC0415 - local --help runs only, never at import
    done = subprocess.run([sys.executable, *argv, "--help"], capture_output=True, text=True,
                          timeout=60, cwd=FORGE_ROOT, check=False)
    if done.returncode != 0:
        raise RegistryError(f"{' '.join(argv)} --help exited {done.returncode}")
    return sorted(set(_OPTION.findall(done.stdout)))


def tool_options(registry: dict | None = None) -> dict:
    """Each prefix-resolving precheck tool's real option list, from its own
    `--help` (and each subcommand's, keyed `<path> <sub>`). Runs local
    `--help` only. Its own load checks no examples (harmonic-forge#1772,
    operator Q14): classify reads the file this rebuilds."""
    registry = registry if registry is not None else load(check_examples=False)
    out: dict[str, list[str]] = {}
    for tool, mode in precheck_modes(registry):
        if not mode["prefix"] or not tool["path"].endswith(".py"):
            continue
        path = str(Path(tool["root"]) / tool["path"])
        subs = [t for t in mode["match"] if not t.startswith("-")]
        key = " ".join([tool["path"], *subs])
        if key not in out:
            out[key] = _help_options([path, *subs])
    return dict(sorted(out.items()))


def tool_options_document(registry: dict | None = None) -> str:
    return json.dumps(tool_options(registry), indent=2, sort_keys=True) + "\n"


def options_problems(registry: dict, path: Path = TOOL_OPTIONS_FILE) -> list[str]:
    try:
        current = Path(path).read_text(encoding="utf-8")
    except OSError:
        return [f"{path} is missing: run `python3 tools/registry/effects.py options`"]
    if current != tool_options_document(registry):
        return [f"{path} is stale: run `python3 tools/registry/effects.py options`"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("validate", help="schema, citations and declarations")
    check.add_argument("--repo-root", type=Path, default=None,
                       help="a consuming repo whose .claude/effects.toml is merged")
    sub.add_parser("inventory", help="print tools/gh/_preflight.py's table")
    sub.add_parser("gaps", help="print the decision 6 gap list")
    sub.add_parser("layerset", help="print registry-v1.json")
    sub.add_parser("options", help="write tools/precheck/tool_options.json from each tool's --help")
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            registry = load(args.repo_root)
            backstop_problems(registry)
            cite_problems(registry)
            problems = declaration_problems(registry)
            if args.repo_root is None or Path(args.repo_root).resolve() == FORGE_ROOT:
                problems += mise_problems(registry) + options_problems(registry) + examples_missing(registry)
            if args.repo_root is not None and Path(args.repo_root).resolve() != FORGE_ROOT:
                problems += declaration_problems(registry, args.repo_root, dirs=())
            for problem in problems:
                print(f"effects: {problem}", file=sys.stderr)
            if problems:
                return 1
            tools = sum(1 for t in registry["tools"] if "alias_of" not in t)
            modes = sum(len(t["modes"]) for t in registry["tools"])
            print(f"effects: valid -- {tools} tools, {modes} modes, {len(registry['libraries'])} libraries, "
                  f"{len(registry['data'])} data files, {len(registry['outside'])} outside families")
        elif args.command == "inventory":
            print(inventory())
        elif args.command == "gaps":
            print(gaps())
        elif args.command == "options":
            TOOL_OPTIONS_FILE.write_text(tool_options_document(), encoding="utf-8")
            print(f"effects: wrote {TOOL_OPTIONS_FILE}")
        else:
            sys.stdout.write(layer_set_document())
    except RegistryError as exc:
        print(f"effects: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
