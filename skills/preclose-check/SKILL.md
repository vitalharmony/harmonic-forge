---
name: preclose-check
description: Run an adversarial pre-close check on Tooling Exception work before requesting closure — spawn fresh-context refuters against the finished diff, discard findings without a concrete failure scenario, and post the survivors and the dismissals verbatim to the issue. Use after implementing a Tooling Exception issue and before asking the operator to close it. NOT a Lane 3 gate and never produces a PASS.
---

# Pre-Close Check — Tooling Exception work

The Tooling Exception is the one path where Lane 1 writes code directly and
then closes the loop on it. The role boundary's entire purpose — a second set
of eyes on every change — is suspended for exactly that class of work. This
fills the gap. It does not close it.

**What this is not.** It is not a Lane 3 gate, not a substitute for one, and
produces no PASS verdict. A subagent panel whose findings Lane 1 interprets
and summarizes is still self-grading with one level of indirection. Say so in
the report; never let the output read as an authorization. **Closure
authority is unchanged: only the operator's explicit `Close H<N>` /
`Close F<N>`.** This skill takes no closing action of its own. Under an IMC
waiver (`rules/lane-tooling-reference.md` R-0384) the closure authority is the
operator's `IMC` line, never this check's output; on such an issue the
cross-family gate is forced, and `--force`, `--allow-dirty`, `--reforge`,
`--cluster-verdict --force`, `--not-triggered` and the in-family fallback
label are refused — each is an IMC stop for the operator. A pending or
unparseable receipt counts. Like BATCH, IMC trusts the operator-typed line and
the session: the receipt and the `## IMC waiver` comment are an audit trail,
not proof against a session that can write files.

## Procedure

1. **Commit the work first.** The refuters review a finished diff, not a
   working tree. Run the handoff's kill checks with `mise run kill-check --
   run --repo <owner/repo> --issue <N> --checks <file>` before `--plan`.
   Keep the checks file and patches outside the tracked tree; `--plan`
   refuses without a covering passing receipt unless the operator uses
   `--force`.
   Order of work (harmonic-forge#1737, R-0424): try each new or changed
   check with `mise run kill-check -- probe --checks <file> --only
   <mechanism-prefix> --worktree` until it kills (it runs against the
   uncommitted tree and writes no receipt, so it proves nothing to the
   gate), then commit, then one `run` at the final head.
   Kill checks run only through `mise run kill-check`, which builds and
   removes its own scratch trees; never apply a kill patch to a copy built by
   hand. Any other working copy a pass builds goes under
   `<scratchpad>/wc-<KEY>/` and is removed after that pass's `--complete`: a
   `git worktree add` copy with `git -C <repo> worktree remove --force <path>`
   (or `rm -rf` then `git -C <repo> worktree prune`, since `rm` alone leaves a
   prunable registration), a plain copy with `rm -rf`
   (harmonic-forge#1654).

   **Where the receipt lives** (harmonic-forge#1869). On a home repo every step,
   the plan included, posts the whole receipt on the issue as
   `## Preclose record — <KEY>`, and is recorded only once that comment is read
   back. The newest one is the receipt; the local file is a cache, so a lost state
   folder changes nothing. After a step that says it is not recorded, run it
   again. After one that says it is not known, open the issue first, and run it
   again only if the newest record does not show it, or if it was a plan, to print
   its panel. While GitHub cannot be read,
   no step records and the merge is refused. Run every step with the
   `~/harmonic-forge` copy of the tool, never a worktree's own.

2. **Plan the panel**, run from the repo under review (the receipt is written
   to a user-level store, `~/.claude/state/preclose/`, shared across
   checkouts the way `BATCH_STATE_PATH` already is — harmonic-forge#778 —
   still keyed by which repo/issue you resolve to, so run it from the repo
   under review):

   ```
   python3 "${HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}/tools/gh/preclose_check.py" \
     --repo <owner/repo> --issue <N> --base origin/main --head HEAD [--tier fast|standard|deep]
   ```

   Or, from a repo carrying the `preclose-check` mise task (harmonic-forge
   itself, or any consumer that ported it per AC2): `mise run preclose-check --
   --repo <owner/repo> --issue <N> --base origin/main --head HEAD`.

   `--repo` is required and never defaulted — a missing value is an argument
   error, not a silent fallback to any one consuming repo (ADR-008 decision 2).

   **The panel arm (harmonic-forge#890).** The plan prints `arm:`, the panel
   this issue runs. It is decided once, at the issue's first plan, and recorded
   as an enrollment event in `<repo>_<issue>.enrollment.jsonl` beside the
   receipts; every later plan and `--complete` reads that record and nothing
   else. Run the arm printed: `manual` is the hand-spawned panel below, and
   `workflow` runs harmonic-forge#891's saved workflow with the printed
   `Workflow name: "preclose-panel" args: {...}` invocation.
   - While the experiment is not enrolling (`preclose_enrollment.py --status`),
     a new issue is recorded `pre-experiment`: run the manual panel. That issue
     stays `pre-experiment` for its whole life. The operator turns enrollment on
     with `preclose_enrollment.py --enroll --note "<why>"`, once #891's
     workflow can run; assignment is then by hash of `repo#issue`, never chosen.
   - To take an issue off its assigned arm at its first plan, pass `--arm
     manual|workflow --arm-reason "<why>"`. To change an issue already enrolled,
     pass `--re-enroll manual|workflow --arm-reason "<why>"`, which records a new
     event; a plain `--arm` cannot change an enrolled issue. An issue whose arm
     differs from its assignment leaves the comparison.
   - `preclose_pass_report.py --by-arm` compares the arms, one row per issue.

   It computes the panel from blast radius (primary) and `Tier` (secondary),
   prints one lens per refuter, and writes a receipt that counts passes per issue
   (at most two; see "Two passes, then sticky-wicket or the operator" below).
   Blast radius leads because every incident in this class so far was a small
   diff — a hook that locked out Bash, `l1_post.py`'s worktree-overlap check,
   a stale `harmonic-forge` checkout. Sizing by diff size would have
   under-reviewed all three. R-0382 therefore shrinks only a Tier `fast` diff of
   under 100 counted lines whose paths the planner does not flag; a flagged
   path keeps the full panel at any size.

3. **Spawn one `preclose-inspection` agent per lens — fresh context, never a
   fork.** A fork inherits the reasoning that produced the defect and anchors
   on the same assumptions. Give each agent only:
   - the issue's acceptance criteria,
   - the diff,
   - the repo,
   - the issue's newest `## Ruled residuals — <KEY>` comment, verbatim, if
     one exists (harmonic-forge#1836).

   That comment is the issue's one record of residuals the operator has
   already ruled on. Lane 1 writes it with `mise run post-comment` after each
   operator ruling: first line `## Ruled residuals — <KEY>`, then one fenced
   `json` block holding a list of `{"id": "RR<n>", "path": "<repo path>",
   "mechanism": "<one line>", "ruling": "<URL of the operator's ruling>"}`.
   A newer residuals comment replaces the older one whole.

   Tell them nothing about why you made the choices you made. Run them
   concurrently; they are independent by design.

4. **Filter.** Discard any finding without a `file:line`-anchored concrete
   failure scenario — specific input or state, and the wrong behavior it
   produces. Adversarial agents generate plausible-but-wrong criticism
   prolifically, and an unfiltered report trains the reader to skim. Where a
   stronger filter is wanted, require a majority of the panel to raise the
   same finding.

5. **Evaluate the cross-family gate** (harmonic-forge#701). Write every
   finding the panel returned to a JSON list of `{anchor, scenario, mechanism}` objects,
   survivors and dismissed alike. Give each one you dismissed a
   `"dismissed": "<reason>"` field, so it does not count as a survivor.
   `mechanism` names the approach that failed, not the symptom, and is
   required for every survivor when `--complete` records the pass; `--gate`,
   `--post-verdict`, and dismissed findings do not require it.
   Copy each refuter's `repro` (`{command, reproduced, exit_status,
   ran_at_sha}`), or its `Repro: unavailable — <why>` as
   `"repro_unavailable": "<why>"`, and its `threat` (`good-faith` |
   `hostile-author`) onto every survivor. `--complete` refuses a survivor
   without them (harmonic-forge#1767). A cross-family survivor's brief asks
   for neither: Lane 1 sets its `threat`, and records `repro` only from a
   command the envelope shows executed for that finding, else
   `repro_unavailable`. They feed the stop-rule shadow that `--complete` and
   `--post-verdict` record (harmonic-forge#1189), together with
   `--threat-model good-faith|hostile-author` (the declared model) and
   `--reverify <json>`.

   **Ruled residuals (harmonic-forge#1836).** Copy a panel finding's
   `Residual: <id>` line, or a cross-family claim's `Residual: <id>` tag, into
   the finding's `"residual"` field (as `threat` is set on cross-family
   survivors), and pass `--residuals-url <comment URL>` naming the record.
   A finding is set aside only when it cites an id in the record AND its
   anchor's file is exactly that residual's `path`; it is then dismissed with
   the ruling's link as its reason, and never counts as a survivor or a
   hostile-author block. Anything else (an unknown id, another file, no
   citation) stays a survivor: the match fails toward survivor.

   `--reverify` holds one entry per anchor the epoch still owes: every
   anchor an earlier pass, or a carried post-verdict check, classed blocking
   or unknown. Each is `{anchor, command, exit_status, head}`, its command the
   regression test written for that finding and run at this head, or
   `{anchor, unavailable: "<why>", head}` when no test can reproduce it.
   A residual the operator ruled unfixable after an earlier pass blocked its
   anchor still owes an entry; record it as `{anchor, unavailable: "ruled
   residual <id>: <ruling URL>", head}`.
   `--complete` refuses when an owed anchor has no entry at this head; a
   reforge epoch's first pass owes none. The shadow never changes an exit
   code or a printed verdict.

   Each finding may carry `source`: `panel` (the default when omitted) or
   `cross-family`, exactly and case-sensitive; any other value, empty
   included, refuses and records nothing (harmonic-forge#1419). The gate
   counts **panel** survivors only, so run `--gate` on the panel's findings.
   When the branch runs, add the cross-family read's findings to the same file
   with `"source": "cross-family"` before `--complete`: they count toward the
   recorded survivors, mechanisms, shadow, hostile-author block and cluster
   check, never toward the gate, and `--complete` refuses them without
   `--envelope`. At `--post-verdict`, `source` is optional and, if present,
   must be `cross-family`.

   **`--threat-model` is required at `--complete`** (harmonic-forge#1330), and
   its source is the handoff's `**Threat model:**` line; absent or unknown,
   `--complete` refuses and records nothing. On a pass declared
   `hostile-author`, every survivor whose `threat` is not exactly `good-faith`
   (a `hostile-author` tag, an unknown tag or no tag) refuses the merge gate
   for the head that pass covers, until a later pass no longer carries it. A
   `good-faith` pass never blocks. Set each survivor's tag before `--complete`:
   a no-op commit cannot clear a recorded block. A forced `--complete` records
   the findings of the review that covered that head; after a sticky-wicket
   PATCH that is the post-verdict check's findings file, so an unresolved
   hostile-author post-verdict survivor blocks the forced head. A recorded
   block clears only by a fix on a new head, or by the operator's plain
   `FORCE <KEY>:` line re-recording the same head with the finding dismissed
   and its reason posted verbatim. `--post-verdict` keeps the flag optional;
   there it feeds only the shadow (absent means `UNKNOWN`).
   Then run:

   ```
   python3 "${HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}/tools/gh/preclose_check.py" \
       --repo <owner/repo> --issue <N> --gate --findings <file> [--residuals-url <comment URL>]
   ```

   Pass `--residuals-url` whenever a residuals comment exists. Pass the same
   `--residuals-url` to `--gate` and `--complete`, so both count the same
   panel survivors.

   The script applies the step-4 filter itself and decides. **Silence triggers
   the branch; findings do not.** That is not a bug to correct: a unanimous
   no-defect verdict from one model family cannot be told apart from a blind
   spot that family shares with the implementer, while a panel that found real
   defects has already given you work, and the clean re-run after the fix —
   **pass 2 of at most 2** — is where the gate fires. A high-blast diff (the same patterns as step 2), or
   the operator asking (`--cross-family`), also triggers it. Tier never does.

   When it triggers, take the branch exactly as
   `~/harmonic-forge/rules/cross-family-review.md` states. Its `--caller` is
   the family of the session that **implemented the diff**, so the review
   comes from the other family (R-0358, harmonic-forge#848). That file is the
   whole mechanism, and this skill deliberately does not restate it.
   When a residuals comment exists, build the brief with `--evidence-run "gh
   api repos/<owner>/<repo>/issues/comments/<id> --jq .body"`, and append to
   `--question`: "The evidence includes the issue's ruled residuals. End any
   claim that repeats one (same file, same mechanism) with `Residual: <id>`. A
   claim that repeats a residual and adds anything new is two claims: only the
   pure repeat carries the tag."  The
   branch is part of this **one** pass, not a second round. Record the pass
   with `--envelope <envelope path>` when the branch ran, or `--not-triggered`
   (`--own-model <your session's model>` is required on every `--complete`)
   when it did not, or `--envelope` when a call ran though the gate did not
   trigger (harmonic-forge#1641: it records `cross_family_required: false` and
   `cross_family_unrequired: true`). The script runs `cross_family_provenance.py`
   itself: there is no flag to type a label. It refuses a label that
   contradicts the gate, except a cross-family call run on a not-triggered
   gate, which it records as run though not required, and it refuses a second `--complete` on the same diff. A call that could not
   run records its `in-family fallback` label, never relabelled.
   Run `--complete` and `--post-verdict` from the issue's implementation
   worktree: both refuse a head with no diff against the base, and
   `--complete` refuses a head the plan did not target (harmonic-forge#1646).
   Run the cross-family call with `--cwd` set to that same implementation
   worktree, at the head being recorded: the call stamps its envelope with that
   head, and `--complete`/`--post-verdict` refuse an envelope bound to another
   head, another issue, an earlier pass or an already recorded call
   (harmonic-forge#1699).

   ```
   python3 "${HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}/tools/gh/preclose_check.py" \
       --repo <owner/repo> --issue <N> --complete \
       --findings <file> (--envelope <envelope path> --cross-family-ms <ms> | --not-triggered) \
       --own-model <your session's model> --threat-model <good-faith|hostile-author> \
       (--panel-tokens <sum> --panel-ms <ms> | --cost-unavailable "<reason>")
   ```

   **Run that command with `--dry-run` added first** (harmonic-forge#1880). It
   lists every defect in one run (a blocked check says `not checked`) and records
   nothing. A clean one writes the precheck receipt the real run needs: an
   unforced `--complete` without it is refused. The receipt goes stale when the
   head, an argument, a named input file or the issue's preclose receipt changes,
   and after 30 minutes. A forced `--complete` takes no dry run; check it with
   `--force-probe`.

   A cross-family call that ran though the gate did not trigger takes the
   `--envelope` form (run though not required); `--not-triggered` alone
   refuses its `source=cross-family` findings.

   **Record what the pass cost (harmonic-forge#889).** Every `--complete` is
   measured, and the pass is refused without it:
   - `--panel-tokens` is the sum of each refuter's completion-notice
     `subagent_tokens`. It excludes the cross-family call.
   - `--panel-ms` is first-spawn-to-last-result wall-clock: the longest
     refuter's `duration_ms` when they run concurrently, or the sum when they
     run one after another.
   - `--cross-family-ms` is required with `--envelope`. It is the wall-clock
     of the `cross_family_call.sh` run, which you measure around the call.
     Codex reports no tokens, so they are recorded as unavailable, never as
     zero. `--post-verdict` takes `--cross-family-ms` only.
   - `--cost-unavailable "<reason>"` stands in for the two panel flags only
     when the runtime reported no usage. It is recorded, never silent.

   Neither figure includes this session's own orchestration cost, which a
   lane session cannot read. Each completed pass also writes one
   `preclose.pass.completed` telemetry event, and
   `tools/gh/preclose_pass_report.py` reports tokens and wall-clock per pass.

6. **Post to the issue, verbatim** — via whichever wrapper this repo declares
   for Lane 1 comment posting (HRSE2/cymagraph-infra's `mise run lane-comment`;
   harmonic-forge's own `mise run post-comment`), never a raw `gh` call — see
   your repo's own Lane-1-posting rule for why. Include:
   - every surviving finding, in the refuter's own words,
   - **every dismissed finding, with your reason for dismissing it.**
   - after the dismissed findings, a separate `Ruled residuals set aside`
     table, `| Anchor | Residual | Ruling |`, from `--complete`'s
     `residual-dismissed` lines (harmonic-forge#1836), so the operator sees
     what was set aside under an earlier ruling.
   - the kill-check results table (AC, mechanism, verdict) from the receipt.

   Define the survivor table as `| # | Anchor | Scenario | Mechanism |`, and
   follow it with the pass's full distinct normalized mechanism list. When
   pass 1 reports a cluster, invoke sticky-wicket before fixing anything and
   record its posted verdict with `--cluster-verdict PATCH|REFORGE
   --comment-url <url>`.

   The dismissals are not optional. Without them the check is invisible and
   unfalsifiable — the operator sees another Lane 1 self-report rather than
   an auditable record. Publishing what you overruled is the whole
   difference.

7. **Act on the survivors**, then hand back to the operator. State plainly
   that the check ran, what it found, and that closure is theirs to call. A
   survivor whose fix needs a new mechanism (a new function, file, state, trap
   or external call) is resolved by deleting the feature it attacks or by
   asking the operator, never by patching the mechanism in (R-0381).

## Two passes, then sticky-wicket or the operator

Before pass 2, two or more pass-1 survivors sharing the same mechanism route
to sticky-wicket. `--plan` and `--complete` refuse until `--cluster-verdict`
records PATCH; REFORGE refuses an ordinary pass and proceeds only under the
operator's `--force --reforge`, which starts a new epoch. An unresolved
cluster may be bypassed by the operator's `--force` (with or without
`--reforge`). Each override needs the operator's FORCE grant of its own
mode (`rules/lane-tooling-reference.md` § FORCE, R-0418): `FORCE <KEY>: …` for
`--force`, `FORCE <KEY> reforge <sha>: …` for `--force --reforge`, and
`FORCE <KEY> cluster: …` for `--cluster-verdict --force`. The cluster and verdict survive planned and completed receipt
writes and do not count as a pass. An issue takes at most two reforge
epochs (harmonic-forge#1330): once two are recorded, a REFORGE verdict names
the cap instead of the `--force --reforge` step.

**At most two passes per issue** (operator ruling 2026-09-30,
harmonic-forge#834). Pass 1 reviews; pass 2 verifies the fixes on the new
head. **A clean rebase of a reviewed head is not a pass** (harmonic-forge#1077):
each pass records the head's change identity (head SHA, merge base with
origin/main, tree), and a head is accepted when it is the reviewed SHA, or a
clean `git merge-tree` replay of the reviewed commit onto the head's own base
gives exactly its tree (only package.json `version` and package-lock.json
`version`/`packages[""].version` are exempt). patch-id is never an acceptance
basis: it ignored hunk position. The gated merge must carry
`--match-head-commit <accepted head>`, and the merge hook's deny message prints
it. A receipt recorded before #1077 is accepted at its exact SHA only.

A third pass never runs:

- **Both passes left surviving findings** → invoke the **sticky-wicket**
  agent. "Patch" means the operator's `--force` covers the final head, with no
  third panel, **after one post-verdict check** (harmonic-forge#838): a
  single cross-family refuter, run per `rules/cross-family-review.md`, reads
  only the patch (`<pass-2 head>...<final head>`), and
  `preclose_check.py --repo <owner/repo> --issue <N> --post-verdict --base <pass-2 head>
  --envelope <path> --findings <file> --own-model <model>` records it.

  The brief's `--question` states two things (harmonic-forge#1730). First, the
  issue's declared threat model, with the actor table and the "Trusted in
  both" list quoted from `templates/lane1-handoff.md` § Threat models, and the
  trust boundary: the branch's committed content is under review; the local
  git config, `.git` metadata, process environment and working directory are
  trusted, meaning nobody is assumed to tamper with them. A wrong result under
  an ordinary setting of any of them is still a finding. Second, that an
  anchor on a line the branch did not write is pre-existing, unless the branch
  made that line reachable or made it fail. "The branch" is every commit since
  its merge base with `origin/main`, not only the patch this check reads. The
  two standard `dismissed` reasons are `outside the trust boundary` (it needs
  trusted state tampered with) and `pre-existing: <issue it is routed to>`.
  Post each dismissal with its reason to the issue, as step 6 does for a pass,
  and rule the same finding the same way in any later check.

  **A hand-resolved rebase of the pass-2 head** (harmonic-forge#1662), which
  that command refuses as not a clean replay: **before** building the
  cross-family brief, run two read-only commands from the worktree —
  `git merge-tree --write-tree --name-only --no-messages -z --merge-base
  <rec_base> <new_base> <pass-2 head>` (`<rec_base>` is the pass's recorded
  `merge_base_sha`, `<new_base>` is `git merge-base origin/main <base>`; the
  first NUL-separated field is the replay tree, the rest the conflicted
  paths) and `git --literal-pathspecs diff --no-ext-diff --no-textconv --full-index <replay tree> <base> -- <paths>`
  (`--full-index`: full blob ids, so the hash never depends on the object store, D88)
  — and pass that diff's output to the brief as an `--artifact` file beside
  `base..head`.

  Then record with `preclose_check.py --repo <owner/repo> --issue <N>
  --post-verdict --base <base> --envelope <path> --findings <file>
  --own-model <model>` plus one `--resolved-path <path>` per conflicted
  path and `--resolution-sha256 <sha256sum of the artifact>` (operator D92:
  a mismatch refuses, without printing the expected hash), and post the
  printed `resolution_diff_sha256` with the FORCE request; D92's equality
  check makes it the artifact's hash, so one hash is posted. The script
  accepts the base only when the conflicted set equals the declared paths,
  the base's tree differs from the replay
  only there (regular text files, no mode change), range-diff pairs every
  pass-2 commit one-to-one, the rebased range has no merge, its base is on
  `origin/main` whatever `--main` is, and the base is an ancestor of the
  head; the merge hook's acceptance is unchanged. Only one shape qualifies
  (operator D58): every conflict is a `CONFLICT (contents)` on a regular file
  with stages {1,2,3} in one mode, carrying no git attribute at all; the
  replay prints no message but `Auto-merging` and those conflicts; and every
  declared path's resolution differs from its replay copy. Everything else
  refuses: add/add, any mode difference, modify/delete, rename/delete,
  file/directory, binary, symlink and submodule conflicts, directory-rename
  and submodule notices, any attribute on a declared path (`git check-attr
  -a`, in-tree `.gitattributes` or `info/attributes`), and a declared path
  left as the replay wrote it. A shallow repository, or one with an
  `info/grafts` file, refuses before any merge base is computed (D93).
  Every git call it makes is isolated (operator D82, D88): the environment
  is built from nothing, so no inherited variable (`GIT_DIFF_OPTS`,
  `GIT_EXTERNAL_DIFF`, any `GIT_CONFIG*`, `PATH` among them) reaches git;
  system and global config and system attributes are cut off
  (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`,
  `GIT_ATTR_NOSYSTEM=1`, `HOME` and `XDG_CONFIG_HOME` an empty directory);
  and `-c` pins every diff, merge and
  log setting that shapes the hashed bytes or runs a program to git's
  default (`core.fsmonitor`, `core.attributesFile`, `log.showSignature`, the
  diff prefixes, context, algorithm and order file, `merge.conflictStyle`,
  `merge.renormalize`, among others). Since harmonic-forge#1714 the same
  isolated git runs every git call on the gate path, and `accepts` (the
  clean-replay check behind the plan, `--complete`, the kill-check receipt,
  carry-forward and the merge hook) applies the same config and ancestry
  refusals before its replay. Every call pins the named repository's git
  dir and work tree (`GIT_DIR`, `GIT_WORK_TREE`), so a repo-local
  `core.worktree` never makes it read another repository; a repository git
  cannot read refuses, naming git's error. `git status` alone sees the
  user's global config, so git applies their own ignore file however it is
  set. Before its first merge-tree it reads
  the repo-local (and, with `extensions.worktreeConfig`, worktree) config
  once and refuses every key outside a fixed allowlist, naming each: the
  `core.*` keys `git clone` writes, `core.hooksPath`,
  `push.autoSetupRemote`, `pull.rebase`, `rerere.enabled` (operator D135),
  `remote.<name>.url`/`fetch`/`pushurl`/`gh-resolved`,
  `branch.<name>.remote`/`merge`/`rebase`/`vscode-merge-base`,
  `extensions.worktreeConfig`/`objectFormat`, `user.name`/`email`, and
  `credential[.<url>].helper`/`username`/`useHttpPath` (operator D134: a
  helper runs only on network access, which nothing here makes; the
  promisor and partial-clone keys a lazy fetch needs stay refused). Any
  other local key refuses, harmless or not (a `submodule.*` or
  `filter.lfs.*` entry included), so run it from a
  checkout whose local config holds only those (with
  `extensions.worktreeConfig` on and no `config.worktree` file, the
  worktree listing is empty, D93). Run the two artifact commands above
  exactly as the recorder runs git (D93): under `env -i` with only the
  recorder's allowlisted variables (`_isolated_env` in
  `tools/gh/preclose_passes.py`) and its `-c` pins (`_PINNED_CONFIG`), or
  an inherited variable such as `GIT_DIFF_OPTS`, or a global diff setting,
  changes the artifact's bytes and D92's hash check refuses. From the
  worktree top, with `<empty dir>` a new empty directory and `<git
  arguments>` each command's arguments after `git`:

  ```sh
  env -i PATH=/usr/bin:/bin LANG=C LC_ALL=C TZ=UTC HOME=<empty dir> XDG_CONFIG_HOME=<empty dir> GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1 git $(python3 -c 'import sys; sys.path[:0] = sys.argv[1:]; import preclose_passes as p; print(" ".join("-c " + pin for pin in p._PINNED_CONFIG))' "${HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}/tools/gh") <git arguments>
  ```

  **A hand-resolved rebase of a recorded head** (harmonic-forge#1756): when
  the merge gate refuses a hand-resolved rebase (HEAD) of the issue's last
  gate-accepted head (the last pass, forced complete included, or an earlier
  rebase verdict; an unforced post-verdict head refuses, so force it first,
  D28), build the same two artifact commands above with `<pass-2 head>` the
  recorded head and `<base>` HEAD, put that diff in the cross-family brief
  verbatim, and record with `preclose_check.py --repo <owner/repo> --issue
  <N> --rebase-verdict --findings <file> --envelope <path> --brief <brief>
  --own-model <model> --threat-model <good-faith|hostile-author>` plus one
  `--resolved-path` per conflicted path and `--resolution-sha256`. The
  brief's sha256 must be the envelope's `binding.brief_sha256`, and the brief
  must carry the computed diff (D30). Any finding, dismissed or not, in the
  findings file or the envelope refuses (D26): correct the resolution and
  re-run. A hostile-author issue (the flag, any recorded pass, or the route
  store's handoff floor, D29) needs the operator's `FORCE <KEY> rebase <full
  sha>` grant, spent last (D25). A clean rebase refuses: the gate already
  accepts it. The record is not a pass, and a new pass makes it stale.

  The post-verdict check is not a pass and never counts toward the
  cap. Until it is recorded for the final head, `--force` refuses and names
  it. A surviving finding from it goes to the operator with the `--force`
  request. "Reforge" means a new approach, and the pass count restarts —
  but **only the operator starts it**: `--reforge` runs only together with
  `--force` (an operator instruction), and even then refuses a diff a
  completed pass already reviewed. No branch name, rename or detached HEAD
  resets the cap. **At most two reforge epochs per issue**
  (harmonic-forge#1330): planning a pass and `--complete` both refuse a third
  `--force --reforge` with or without a FORCE grant, before the grant is
  spent, and it goes to the operator as a re-scope decision.
- **Anything else** (pass 2 was clean but the diff changed again, or you
  dispute a finding) → **escalate to the operator**.

The script enforces this: `--plan`/`--complete` refuse a third pass and name
which of the two cases applies, and the merge hook stops offering "run the
pass" once two are recorded. A thread comment saying "pass N of M" is not
authority; the receipt's `pass_count` is. `--force` exists for an operator
instruction, not for your own judgment.

## When it fires

**On request, and on any Tooling Exception close you judge to carry real
blast radius.** Operator decision, 2026-08-22, closing the open question
hrse#1208 reserved.

Automatic on every close was the more honest option in principle — the hole
exists whether or not either party remembers it is there — and was rejected
on measured cost: the first two runs took roughly 370k subagent tokens and
three minutes each, on four-file diffs. A mandatory panel in front of every
trivial tooling merge is not worth that. **Do not re-litigate this without
new cost evidence.**

Judgment still applies on the blast-radius half: `tools/gh/preclose_check.py`
computes the panel from the diff, and anything touching hooks, hook wiring,
CI, live data, or a lane launcher escalates to the full panel regardless of
Tier or diff size. If you are unsure whether a change qualifies, run the planner — it is
cheap and only the refuters cost anything.
