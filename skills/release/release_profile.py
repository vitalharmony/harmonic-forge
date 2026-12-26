#!/usr/bin/env python3
"""Join the shared release steps with one repo's profile (harmonic-forge#2172).

    release_profile.py read --project-root <path> --version <X.Y>

Prints the whole procedure for that repo and release: the template in `SKILL.md`,
with the profile's facts filled in, its own steps added and every step numbered.
It exits 1 with one line, and prints no step, when anything is missing or wrong.
It never falls back to another repo's values.

The schema has no key that removes or changes a shared step. It cannot judge
content: a `gate` that names a weak task, or prose in an added step that argues
against a shared one, is for the operator who reviews the profile.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MASTER = HERE / "SKILL.md"
SCHEMA = HERE / "schema" / "release.config.schema.json"
PROFILE = Path(".claude/release.config.json")
TEMPLATE_MARK = "<!-- release-template -->\n"

#: After `0.9` comes `1.0`, so the minor number is one digit in every repo.
VERSION = re.compile(r"(?:0\.[1-9]|[1-9]\d*\.\d)")
STEP = re.compile(r"^1\. \*\*(.+?)\*\*", re.M)
POINT = re.compile(r"^<!-- at: ([\w-]+) -->\n", re.M)
FIELD = re.compile(r"\{\{(.*?)\}\}")
TYPES = {"object": dict, "array": list, "string": str}

#: One fixed text per value, for each place where a fact changes whole sentences.
VARIANTS: dict[str, dict[str, str]] = {
    "branch": {
        "worktree": """in its own worktree,
   `git worktree add --no-track ~/Harmonic_Projects/.worktrees/{{repo_name}}-release-{{version}}.0 -b release/{{version}}.0 main`.
   Cut it from the live `main`, which the log in {{step:Notes source}} reads, never `origin/main`.
   Every edit, the gate, the commit and the push run in that worktree. The live
   checkout stays on `main` throughout: every lane reads this repo from it, and the
   belt watcher stops when it leaves `main`.""",
        "branch": """before any edit, `git switch -c release/{{version}}.0`.
   Edits on `main` are blocked (harmonic-forge#384).""",
    },
    "remedy_log": {
        "worktree": """Fast-forward the live checkout and keep its `git rev-parse main` as
   `<notes sha>`. Run the skill's `read` command again and follow the new text from
   here. Then rerun the log from {{step:Notes source}} there.""",
        "branch": """Commit, as in {{step:Commit}}, any correction that an earlier start of
   this remedy left uncommitted; the operator still reads it below. Then
   `git switch main`, `git merge --ff-only origin/main`,
   and keep `git rev-parse main` as `<notes sha>`. Run the skill's `read` command
   again and follow the new text from here. Rerun the log from {{step:Notes source}},
   then `git switch release/{{version}}.0`.""",
    },
    "back_to_main": {
        "worktree": """in the live checkout, `git fetch origin`,
   `git merge --ff-only origin/main`, and confirm it is on `main` with
   `git status --short` empty. Then
   `git worktree remove ~/Harmonic_Projects/.worktrees/{{repo_name}}-release-{{version}}.0`
   and `git branch -d release/{{version}}.0`.""",
        "branch": """`git switch main`, `git fetch origin`,
   `git merge --ff-only origin/main`, and confirm
   `git status --short` is empty. Then `git branch -d release/{{version}}.0`.""",
    },
    "gate": {
        "light": """Run `{{light_gate}}` only when both hold: `git status --short` and
   `git diff --name-only origin/main...HEAD` together list nothing but
   `{{notes_dir}}/v{{version}}.0.md`, {{docs_prose}}; and main's CI,
   read as in {{step:CI}} on the SHA `git merge-base HEAD origin/main` prints, is
   green. Otherwise run `{{gate}}`.""",
        "full": "Run `{{gate}}`.",
    },
    "each_milestone": {
        "one": "",
        "several": """ Do the same for {{other_repos}}: each has its own `<n>` and closed
   count, and every milestone read, count and move in this file covers it too.""",
    },
    "each_scan_line": {
        "one": "",
        "several": """, and the same line for
     {{other_repos}}, each with its own prefix letter and milestone number""",
    },
    "each_scan": {
        "one": "",
        "several": """ for each repo, each under its own
   line and with its own letter""",
    },
    "each_close": {
        "one": "",
        "several": """
   Create, re-read and close the milestone in {{other_repos}} the same way, before the
   publish; the proofs below cover their rows too.""",
    },
}


class ProfileError(ValueError):
    pass


def _schema_error(value: object, spec: dict, at: str = "profile") -> str | None:
    """The first mismatch, for the JSON Schema words the schema file uses."""
    kind = spec.get("type")
    if kind and not isinstance(value, TYPES[kind]):
        return f"{at} must be a JSON {kind}, with no key given twice"
    if "enum" in spec and value not in spec["enum"]:
        return f"{at} must be one of {', '.join(spec['enum'])}"
    if "pattern" in spec and not re.search(spec["pattern"], value):
        return f"{at} has an invalid value"
    if isinstance(value, str) and re.search(r"[\r\n]", value):
        return f"{at} has a line break"
    if isinstance(value, list):
        if len(value) < spec.get("minItems", 0):
            return f"{at} is empty"
        for index, item in enumerate(value):
            if error := _schema_error(item, spec["items"], f"{at}[{index}]"):
                return error
    if isinstance(value, dict):
        known = spec["properties"]
        for key in spec.get("required", []):
            if key not in value:
                return f"{at} has no {key!r}"
        for key, item in value.items():
            if key not in known:
                return f"{at} has an unknown key {key!r}"
            if error := _schema_error(item, known[key], f"{at}.{key}"):
                return error
    return None


def load(root: Path) -> dict:
    path = root / PROFILE
    try:
        # A key given twice makes its object None, so the schema refuses it.
        profile = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=lambda pairs: (
            dict(pairs) if len(dict(pairs)) == len(pairs) else None))
    except FileNotFoundError:
        raise ProfileError(f"no release profile at {path}") from None
    except (OSError, ValueError) as exc:
        raise ProfileError(f"cannot read {path}: {exc}") from None
    if error := _schema_error(profile, json.loads(SCHEMA.read_text(encoding="utf-8"))):
        raise ProfileError(f"{path}: {error}")
    return profile


def key(title: str) -> str:
    """How a step is named: its title up to the first comma, bracket, path or end
    mark, ignoring case and spacing."""
    return " ".join(re.split(r"[,(:.`]", title, maxsplit=1)[0].replace("*", " ").split()).casefold()


def next_version(version: str) -> str:
    major, minor = map(int, version.split("."))
    return f"{major + 1}.0" if minor == 9 else f"{major}.{minor + 1}"


def _prose(names: list[str]) -> str:
    quoted = [f"`{name}`" for name in names]
    return " and ".join(filter(None, [", ".join(quoted[:-1]), quoted[-1]])) if quoted else ""


def facts(profile: dict, version: str) -> dict[str, str]:
    worktree = profile["workspace"] == "worktree"
    repos = [entry["repo"] for entry in profile["repos"]]
    out = {
        "version": version, "next": next_version(version),
        "repo": repos[0], "repo_name": repos[0].split("/")[1], "other_repos": _prose(repos[1:]),
        **{name: profile[name] for name in ("name", "prefix", "board_tab", "gate", "notes_source",
                                            "notes_dir", "workspace")},
        "workplace": "release worktree" if worktree else "checkout, on the release branch",
        "docs_args": " ".join(profile["docs"]), "docs_prose": _prose(profile["docs"]),
        "board_command": profile["board_publish"]["command"],
        "board_folder": profile["board_publish"]["folder"],
    }
    if "light_gate" in profile:
        out["light_gate"] = profile["light_gate"]
    chosen = {
        "branch": profile["workspace"], "remedy_log": profile["workspace"],
        "back_to_main": profile["workspace"],
        "gate": "light" if "light_gate" in profile else "full",
        **{name: "several" if len(repos) > 1 else "one"
           for name in ("each_milestone", "each_scan_line", "each_scan", "each_close")},
    }
    return out | {f"variant:{name}": VARIANTS[name][value] for name, value in chosen.items()}


def _added(profile: dict, root: Path, taken: set[str]) -> dict[str, list[str]]:
    """The profile's own steps, as step blocks by insertion point."""
    blocks: dict[str, list[str]] = {}
    for step in profile.get("steps", []):
        path = (root / step["file"]).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ProfileError(f"step file {step['file']} is outside the project")
        try:
            body = path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError) as exc:
            raise ProfileError(f"cannot read step file {step['file']}: {exc}") from None
        if not body or "<!--" in body:
            raise ProfileError(f"step file {step['file']} is empty or holds a comment")
        if key(step["title"]) in taken:
            raise ProfileError(f"step {step['title']!r} uses the title of another step")
        taken.add(key(step["title"]))
        lines = body.splitlines()
        indented = "\n".join([lines[0], *(f"   {line}" if line else "" for line in lines[1:])])
        blocks.setdefault(step["at"], []).append(f"1. **{step['title']}:** {indented}\n")
    return blocks


def _fill(text: str, values: dict[str, str], titles: list[str]) -> str:
    def value(match: re.Match) -> str:
        name = match.group(1)
        if name.startswith("step:"):
            title = name.removeprefix("step:")
            if key(title) not in titles:
                raise ProfileError(f"the text refers to a step {title!r} that does not exist")
            return f"the {title} step"
        if name not in values:
            raise ProfileError(f"the text names a fact {name!r} that has no value")
        return FIELD.sub(value, values[name]) if name.startswith("variant:") else values[name]
    return FIELD.sub(value, text)


def _number(text: str) -> str:
    """Number the steps, and indent a step's later lines under a two-digit number."""
    count, out = 0, []
    in_steps = False
    for line in text.splitlines():
        if STEP.match(line):
            count, in_steps = count + 1, True
            line = f"{count}.{line[2:]}"
        elif in_steps and line and count > 9:
            line = f" {line}"
        out.append(line)
    return "\n".join(out) + "\n"


def join(root: Path, version: str) -> str:
    if not VERSION.fullmatch(version):
        raise ProfileError(f"version {version!r} is not X.Y with one digit after the dot")
    profile = load(root)
    template = MASTER.read_text(encoding="utf-8").partition(TEMPLATE_MARK)[2]
    shared = {key(title) for title in STEP.findall(template)}
    added = _added(profile, root, shared)
    joined = POINT.sub(lambda m: "".join(added.get(m.group(1), [])), template)
    titles = [key(title) for title in STEP.findall(joined)]
    text = _fill(joined, facts(profile, version), titles)
    if "{{" in text:
        left = text[text.index("{{"):][:60].splitlines()[0]
        raise ProfileError(f"the text holds a '{{{{' that was not filled in: {left}")
    return _number(text).lstrip("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Join the shared release steps with a repo's profile.")
    read = parser.add_subparsers(dest="command", required=True).add_parser(
        "read", help="print the whole procedure for one release")
    read.add_argument("--project-root", required=True, type=Path)
    read.add_argument("--version", required=True, metavar="X.Y")
    args = parser.parse_args(argv)
    try:
        text = join(args.project_root.expanduser(), args.version)
    except ProfileError as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
