"""What gh_issue.py checks in an issue's own text: retired names it cites, and its labels."""

import re

from retired_artifacts import RETIRED_ARTIFACTS, RETIRED_COMMAND_FRAGMENTS

_BACKTICK_SPAN = re.compile(r"`([^`\n]+)`")


_PATH_KEY_SUFFIXES = (".py", ".md", ".toml", ".json")


def _is_path_key(key: str) -> bool:
    return "/" in key or key.endswith(_PATH_KEY_SUFFIXES)


#: harmonic-forge#1113 reforge pass 1. A path key's left boundary is the span
#: start, whitespace, a quote, "(", "=", or a "/" ending a directory prefix
#: (`~/harmonic-forge/GEMINI.md`); its right boundary is the span end,
#: whitespace, a quote, ")", ",", ";", ":" or "/" (a directory descendant).
#: "." and "-" are never boundaries, so `GEMINI.md.template` and
#: `tools/gemini-other/` are not flagged.
_PATH_LEFT = r"(?:(?<=[\s\"'(=/])|^)"
_PATH_RIGHT = r"(?=$|[\s\"'),;:/])"


def _path_key_pattern(key: str) -> re.Pattern[str]:
    # A directory key ("tools/gemini/") matches with or without its slash.
    return re.compile(_PATH_LEFT + re.escape(key.rstrip("/")) + _PATH_RIGHT)


def find_retired_citations(body: str) -> list[tuple[str, str]]:
    """(name, replacement-note) for each backtick-quoted retired artifact.

    harmonic-forge#379. Scoped to backtick-quoted spans -- never a bare
    word. That scope is deliberate, not an afterthought: the
    backlog-premise audit this check is drawn from found bare-word matching
    responsible for its worst false positives (flagging "Estimate" in every
    issue that correctly states one per HRSE2's planning rules (R-0268–R-0274,
    `.claude/skills/lane1-gate/SKILL.md` § Estimation and decomposition),
    flagging "Devin" in the issue whose whole point was scrubbing Devin
    references). A normal issue's free-text "Estimate: N points" line is
    never backtick-quoted, so it is excluded by construction.

    Inside a span (harmonic-forge#1113, sticky-wicket reforge): the
    requirement is that the retired name *occurs* in the span, not that
    the span equals it.
    - Path-shaped keys (containing "/" or ending in .py/.md/.toml/.json)
      match anywhere in the span between a left and a right boundary
      (`_PATH_LEFT`/`_PATH_RIGHT`), so prefixed paths, descendants,
      `cat GEMINI.md` and quoted paths are flagged, and longer names
      sharing a prefix (`GEMINI.md.template`) are not.
    - Word keys (`Estimate`, `Priority`, `L2P`, ...) still need the whole
      span to equal the key -- the #379 false-positive guard.
    - `RETIRED_COMMAND_FRAGMENTS` are regexes searched in the span, so
      `=` versus space and shell punctuation do not matter.
    """
    seen: list[tuple[str, str]] = []

    def add(name: str, note: str) -> None:
        if (name, note) not in seen:
            seen.append((name, note))

    for span in _BACKTICK_SPAN.findall(body):
        for key, note in RETIRED_ARTIFACTS.items():
            if _is_path_key(key):
                if _path_key_pattern(key).search(span):
                    add(key, note)
            elif span == key:
                add(key, note)
        for pattern, note in RETIRED_COMMAND_FRAGMENTS.items():
            if pattern.search(span):
                add(pattern.pattern, note)
    return seen


#: `tooling-exception` says Lane 1 may execute an issue alone. `tooling` is what
#: keeps Lane 2 from picking it up. They are two halves of one decision and were
#: applied by hand, so they drifted -- 11 issues carried the exception without
#: the label (harmonic-forge#616). Operator: "this is crucial for avoiding
#: overlap." Same shape as #590/#594/#605: a rule that exists and is not reached
#: at the point of use.
_IMPLIED_LABELS = {"tooling-exception": "tooling"}

#: harmonic-forge#778 AC1. Matches the two phrasings the issue body names as
#: examples ("Tooling Exception", "Tooling, so Lane 1 handles it") plus the
#: bare noun phrase on its own line, case-insensitive -- a body that
#: self-declares the exception without the arming label is exactly #769/
#: #772/#774's failure mode. Deliberately loose (word boundary, not an exact
#: phrase set): the goal is catching every real declaration, and a false
#: positive here costs one extra `--labels` word, not a silent gap.
_TOOLING_EXCEPTION_BODY_RE = re.compile(r"\btooling[\s,-]+exception\b", re.IGNORECASE)


def normalise_labels(labels: list[str]) -> list[str]:
    """Add every label another label implies, transitively.

    Additive only: this never removes or rewrites what the caller asked for,
    and a label already present is not duplicated.

    **Transitive, not one hop** (harmonic-forge#616 preclose finding). The first
    version iterated the caller's list, so a label added by an implication was
    never itself consulted -- with a chained table `{"a": "b", "b": "c"}`,
    `["a"]` yielded `["a", "b"]` and silently dropped `c`. That would have made
    AC4's promise false: the next editor adds a row, does the data-only change
    the table advertises, and gets a partially-applied result with nothing to
    surface it. A worklist fixes it, and the `seen` guard means a cyclic table
    terminates rather than hanging the filing tool.
    """
    out = list(labels)
    pending = list(labels)
    seen: set[str] = set()
    while pending:
        label = pending.pop(0)
        if label in seen:
            continue
        seen.add(label)
        implied = _IMPLIED_LABELS.get(label)
        if implied:
            if implied not in out:
                out.append(implied)
            pending.append(implied)
    return out
