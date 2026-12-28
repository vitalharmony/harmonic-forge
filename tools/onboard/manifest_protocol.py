"""Protocol-block parsing helpers for :mod:`manifest` (harmonic-forge#705)."""
from __future__ import annotations

import re
from dataclasses import MISSING, dataclass
from pathlib import Path
from string import Formatter


class ManifestError(RuntimeError):
    """The manifest is missing, unparseable, or internally inconsistent."""


@dataclass(frozen=True)
class Protocol:
    """Repo-specific names consumed by the otherwise-portable lane protocol."""

    worktree_name: str
    l1_post_task: str
    lane_comment_task: str
    gate_checkout_task: str
    lane3_begin_task: str
    #: The session boundary's other half (harmonic-forge#730). `lane3_begin_task`
    #: alone described half a cycle: a repo could declare how a Lane 3 session
    #: opens and say nothing about how it closes, and the check that reads these
    #: names would report green having verified four of the five tasks the
    #: universal minimum actually names.
    lane3_end_task: str
    runs_lane3: bool
    #: harmonic-forge#918. The mise task a lane runs as its gate before handing
    #: off (`check` for hrse and harmonic-forge, `ci-check` where CI runs that).
    #: Required, so `ci_plan.py` can always print the steps a lane must pass;
    #: distinct from `gate_checkout_task` (Lane 3's checkout preparation) and
    #: `ci_parity_task` (what a CI-parity check compares against).
    gate_task: str
    #: DJC 2 (harmonic-forge#730). A `runs_lane3` repo either ships
    #: `.claude/gate-adapter.json` or declares `needs_gate_adapter = false`
    #: here. `None` means neither, which is the state the check refuses: an
    #: absent manifest with no declaration is indistinguishable from an
    #: oversight, and silence is exactly what this issue exists to outlaw.
    needs_gate_adapter: bool | None = None
    #: harmonic-forge#802. A repo's CI standard is `verify` -> `mise run
    #: ci-check`; a repo whose CI instead mirrors `check`'s commands against
    #: its own parity tool (hrse's `ci-parity-check-command-sets`) declares
    #: that task name here so `check_ci` treats it as the repo's own
    #: equivalent of `ci-check`, rather than flagging a missing `ci-check`.
    #: `None` means the repo follows the default `ci-check` convention.
    ci_parity_task: str | None = None
    #: harmonic-forge#875. The mise task the `lane3` launcher (and
    #: `lane3-provision`) runs INSTEAD of relinking the gate worktree's
    #: `backend/.env` to the main checkout's (R-0188). It is resolved and run
    #: from the MAIN checkout as `mise run <task> -- --root <gate worktree>`,
    #: so it must accept `--root`; the gate worktree's own ref may predate the
    #: task. Declared only by a project whose gate worktree legitimately owns
    #: its own env -- hrse, whose harmonic-forge#861 file names a disposable
    #: graph. It must write the Lane 3 env files and nothing else, and exit
    #: non-zero unless they are verifiably provisioned. `None` keeps today's
    #: relink exactly.
    lane3_env_task: str | None = None
    #: harmonic-forge#1409. The mise task the gate-readiness sweep runs in Lane
    #: 3's worktree before posting (R-0434). Declared by a repo whose
    #: `lane3_begin_task` refuses on checkable state (hrse); the sweep then
    #: refuses when Lane 3's worktree has no task by this name. `None` keeps the
    #: undeclared behavior: a `lane3-preflight` task runs if present, else
    #: nothing is checked.
    lane3_preflight_task: str | None = None
    #: harmonic-forge#1057. Generated files `lane1-rebase` regenerates on a
    #: rebase conflict instead of exiting 2: repo-relative path -> the mise task
    #: (with arguments) that rewrites it. A declared file must be generated IN
    #: FULL: the tool takes main's side and regenerates, which drops any hand
    #: edit in a partly generated file (README.md's generated blocks,
    #: context-budget.baseline.toml's hand-written increases) -- never declare one.
    rebase_regenerate: dict[str, str] | None = None
    #: harmonic-forge#1057. The mise task run in the rebase prep worktree before
    #: any `rebase_regenerate` task (it is not provisioned). Required whenever
    #: `rebase_regenerate` is declared.
    rebase_provision_task: str | None = None
    #: harmonic-forge#1058. CI-rendered visual baselines: `{glob, workflow,
    #: fetch_task}`. A rebase conflict on a path matching `glob` (component-wise,
    #: `*` never crosses `/`) takes origin/main's side; after the push
    #: `lane1-rebase` dispatches `workflow` with `-f ref=<pushed sha>`, waits,
    #: and runs `fetch_task` (`{run_id}` is the only placeholder) to fetch the
    #: rendered files.
    rebase_visual_baselines: dict[str, str] | None = None
    #: harmonic-forge#1597. True: Lane 1's raw `mise run post-comment` and
    #: `post_comment.py` are refused for this repo.
    lane1_raw_post_comment: bool = False
    #: harmonic-forge#2264. The shared lane tasks this repo replaces on purpose with
    #: its own version, in a repo that includes the shared file. Any other local
    #: version is reported as a copy that hides the shared task.
    lane_task_overrides: list[str] | None = None

    def worktree_names(self, checkout: str) -> list[str]:
        lanes = (2, 3) if self.runs_lane3 else (2,)
        fields = set()
        try:
            for _literal, field, spec, conversion in Formatter().parse(self.worktree_name):
                if field:
                    fields.add(field)
                    if field not in {"checkout", "lane"} or spec or conversion:
                        raise ValueError(field)
            if fields != {"checkout", "lane"}:
                raise ValueError("missing placeholder")
            return [self.worktree_name.format(checkout=checkout, lane=lane)
                    for lane in lanes]
        except (KeyError, ValueError) as exc:
            raise ManifestError(
                "projects.toml: protocol.worktree_name may use only "
                "{checkout} and {lane}") from exc


def load_protocol(raw: object, target: Path, project: str) -> Protocol | None:
    """Parse one nested ``[project.protocol]`` table, rejecting drift."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ManifestError(f"{target}: {project} protocol must be a table")
    known = {f.name for f in Protocol.__dataclass_fields__.values()}
    unknown = set(raw) - known
    if unknown:
        raise ManifestError(
            f"{target}: {project} protocol has unknown key(s): "
            f"{', '.join(sorted(unknown))}")
    # A field carrying a default is genuinely optional; everything else is
    # required. Without this split, adding any optional field would make every
    # existing projects.toml block invalid at once (harmonic-forge#730).
    optional = {f.name for f in Protocol.__dataclass_fields__.values()
                if f.default is not MISSING or f.default_factory is not MISSING}
    missing = known - optional - set(raw)
    if missing:
        raise ManifestError(
            f"{target}: {project} protocol is missing key(s): "
            f"{', '.join(sorted(missing))}")
    if not isinstance(raw["worktree_name"], str):
        raise ManifestError(
            f"{target}: {project} protocol.worktree_name must be a string")
    protocol = Protocol(**raw)
    # A SECOND declaration of the same set as `Protocol`'s fields above, and
    # the two are not derived from each other -- changing one and not the other
    # leaves the new field unvalidated while everything still imports and runs
    # (harmonic-forge#730). Keep them in step.
    task_fields = ("l1_post_task", "lane_comment_task", "gate_checkout_task",
                   "lane3_begin_task", "lane3_end_task", "gate_task")
    for field in task_fields:
        value = getattr(protocol, field)
        if not isinstance(value, str) or not value.strip():
            raise ManifestError(
                f"{target}: {project} protocol.{field} must be non-empty")
    # Optional, but never empty when present: an empty name would make the
    # launcher run `mise run ""` -- or, read as "declared nothing", silently
    # bring back the relink this key exists to stop (harmonic-forge#875).
    # Same for the sweep's preflight (harmonic-forge#1409): an empty name read
    # as "declared nothing" would silently drop the enforcement the key opts into.
    for field in ("lane3_env_task", "lane3_preflight_task"):
        value = getattr(protocol, field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ManifestError(
                f"{target}: {project} protocol.{field} must be non-empty when present")
    _check_rebase_regenerate(protocol, target, project)
    _check_rebase_visual_baselines(protocol, target, project)
    if not isinstance(protocol.runs_lane3, bool):
        raise ManifestError(
            f"{target}: {project} protocol.runs_lane3 must be boolean")
    if not isinstance(protocol.lane1_raw_post_comment, bool):
        raise ManifestError(
            f"{target}: {project} protocol.lane1_raw_post_comment must be boolean")
    overrides = protocol.lane_task_overrides
    shared = [getattr(protocol, field) for field in task_fields if field != "gate_task"]
    if overrides is not None and (not isinstance(overrides, list)
                                  or any(name not in shared for name in overrides)):
        raise ManifestError(
            f"{target}: {project} protocol.lane_task_overrides must be a list of names from: "
            f"{', '.join(shared)}")
    names = protocol.worktree_names("checkout")
    if len(names) != len(set(names)) or any("/" in name or not name for name in names):
        raise ManifestError(
            f"{target}: {project} protocol.worktree_name must produce unique basenames")
    return protocol


def _check_rebase_regenerate(protocol: Protocol, target: Path, project: str) -> None:
    """Validate the harmonic-forge#1057 keys; both are optional."""
    regen, provision = protocol.rebase_regenerate, protocol.rebase_provision_task
    prefix = f"{target}: {project} protocol"
    if provision is not None and (not isinstance(provision, str) or not provision.strip()):
        raise ManifestError(f"{prefix}.rebase_provision_task must be non-empty when present")
    if regen is None:
        return
    if not isinstance(regen, dict) or not regen:
        raise ManifestError(f"{prefix}.rebase_regenerate must be a non-empty table")
    for path, task in regen.items():
        parts = Path(path).parts
        if not path.strip() or Path(path).is_absolute() or ".." in parts:
            raise ManifestError(
                f"{prefix}.rebase_regenerate path {path!r} must be repo-relative")
        if not isinstance(task, str) or not task.strip():
            raise ManifestError(
                f"{prefix}.rebase_regenerate[{path!r}] task must be non-empty")
    if provision is None:
        raise ManifestError(
            f"{prefix}.rebase_regenerate needs rebase_provision_task")


_BASELINE_KEYS = ("glob", "workflow", "fetch_task")


def _check_rebase_visual_baselines(protocol: Protocol, target: Path, project: str) -> None:
    """Validate the optional harmonic-forge#1058 declaration, as #1057's."""
    decl = protocol.rebase_visual_baselines
    prefix = f"{target}: {project} protocol.rebase_visual_baselines"
    if decl is None:
        return
    if not isinstance(decl, dict) or set(decl) != set(_BASELINE_KEYS):
        raise ManifestError(f"{prefix} must be a table with exactly the keys "
                            f"{', '.join(_BASELINE_KEYS)}")
    for key in _BASELINE_KEYS:
        if not isinstance(decl[key], str) or not decl[key].strip():
            raise ManifestError(f"{prefix}.{key} must be non-empty")
    parts = Path(decl["glob"]).parts
    if Path(decl["glob"]).is_absolute() or ".." in parts:
        raise ManifestError(f"{prefix}.glob {decl['glob']!r} must be repo-relative")
    workflow = decl["workflow"]
    if "/" in workflow or not workflow.endswith((".yml", ".yaml")):
        raise ManifestError(f"{prefix}.workflow {workflow!r} must be a workflow file name")
    try:
        fields = {(field, spec, conv) for _lit, field, spec, conv
                  in Formatter().parse(decl["fetch_task"]) if field is not None}
    except ValueError as exc:
        raise ManifestError(f"{prefix}.fetch_task must use {{run_id}} only") from exc
    if fields != {("run_id", "", None)}:
        raise ManifestError(f"{prefix}.fetch_task must use {{run_id}} only")


def normalize_repo(value: str) -> str:
    """Return a lowercase ``owner/name`` from a repo name or GitHub URL."""
    text = value.strip()
    text = re.sub(
        r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)",
        "", text, flags=re.IGNORECASE)
    text = text.removesuffix(".git")
    match = re.fullmatch(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", text)
    if match is None or any(part in {".", ".."} for part in match.groups()):
        raise ManifestError(f"repo {value!r} is not owner/name")
    owner, repo = match.groups()
    return f"{owner.lower()}/{repo.lower()}"


_PART = r"[A-Za-z0-9_.-]+"
#: The origin shapes a lane may launch from (harmonic-forge#1507): a github.com
#: host only, or an absolute local path ending in github.com/<o>/<r>.git (the
#: offline bare repos the launcher tests use; a path has no host to spoof).
_ORIGIN_SHAPES = (
    re.compile(rf"https://github\.com/({_PART}/{_PART})/?"),
    re.compile(rf"git@github\.com:({_PART}/{_PART})/?"),
    re.compile(rf"ssh://git@github\.com/({_PART}/{_PART})/?"),
    re.compile(rf"/(?:[^\0]*/)?github\.com/({_PART}/{_PART}\.git)"),
)


def origin_repo(url: str) -> str:
    """The normalized `owner/name` an origin URL names (harmonic-forge#1507,
    moved here by harmonic-forge#1527 so the overlay can bind to it). The raw
    `owner/repo` is normalized exactly once; it is accepted only when that
    equals the raw text with one trailing `.git` (any case) removed and
    lowercased."""
    raw = next((m.group(1) for shape in _ORIGIN_SHAPES if (m := shape.fullmatch(url))), None)
    if raw is None:
        raise ManifestError(f"origin {url!r} is not a github.com repo URL")
    stripped = raw[:-4] if raw.lower().endswith(".git") else raw
    key = normalize_repo(raw)
    if key != stripped.lower():
        raise ManifestError(f"origin {url!r} names {raw!r}, which normalizes to {key!r}; "
                            "refusing an ambiguous repo key")
    return key


def lane_shorthand_prefixes(platform_root: Path | None = None) -> dict[str, str]:
    """Return the prefix table stated in ``rules/lane-shorthand.md``."""
    root = platform_root or Path(__file__).resolve().parents[2]
    text = (root / "rules" / "lane-shorthand.md").read_text(encoding="utf-8")
    table: dict[str, str] = {}
    in_section = False
    for line in text.splitlines():
        if line.startswith("## "):
            in_section = line.strip() == "## Repo prefixes"
            continue
        if not in_section or not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        match = re.match(r"^`([A-Za-z])`$", cells[0])
        if match:
            table[match.group(1)] = cells[1].strip("`")
    return table
