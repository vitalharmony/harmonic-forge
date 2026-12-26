# harmonic-forge roadmap

Forge's releases, one thesis each. Milestones own release membership; this
file owns what each release means. `drift_check.py` fails when an open
version-shaped milestone has no `## <version>` section here
(harmonic-forge#1382).

## Scheme

| Item | Rule |
|---|---|
| Versioning | SemVer `X.Y.Z`. A minor is a forge release and may break contracts; a patch is optional. |
| Numbering | After `0.9` comes `1.0`, and after `1.9` comes `2.0`: `Y` never goes past 9, so releases sort in order everywhere. `1.0` is only the next number and promises no stability. |
| Milestones | Bare numbers (`0.3`, `1.0`) plus one parking milestone, `Later`. The lowest open number is the current release (R-0404). |
| Version source | The annotated tag `vX.Y.0`. No `VERSION` file, no per-commit bump. |
| Coupling to CymaGraph | None. Forge's series is independent of hrse's (operator decision 184). |
| Cadence | A thesis per release, a soft box of 3 to 4 weeks. Unfinished issues move to the next milestone or `Later` at close. |
| Parking | `Later` holds real work not yet placed in a release. A filing into it owes no handoff and posts an R-0352 deferral (`--deferral-trigger`, `--deferral-owner`). It is reviewed at every release close. A filing into a future numbered release may instead keep its handoff owed with `--parked-with-handoff "<reason>"`, the handoff's `--milestone-ack` (harmonic-forge#1749). |

## 0.3 — precheck enforcement

The first tagged release (`v0.3.0`, above the hand-kept "Draft v0.2"). Thesis:
a gated step is prechecked mechanically before it runs, never tried and
failed (R-0419). Its first content is the precheck-enforcement issues
(F1291, F1292, F1293 and their follow-ups); everything else waits in `Later`
until the operator moves it.

**Shipped 2026-12-14** as `v0.3.0` ([release notes](../release-notes/v0.3.0.md)):
59 issues closed in milestone 0.3, 0 moved out at close.

## 0.4 — gates hold

Thesis: every gate, guard and filing path refuses correctly the first time and
says why; Code Mode is admitted only after its guard acceptance run. Hard
predecessor of CymaGraph 3.4 (operator D119): `v0.4.0` is tagged and verified
installed before hrse 3.4 closes.

**Shipped 2026-12-25** as `v0.4.0` ([release notes](../release-notes/v0.4.0.md)):
131 issues closed in milestone 0.4 (83 completed, 47 not planned, 1 duplicate).

## 0.5 — forge adoptable

Thesis: an adopter reaches an enforced setup from the docs alone (epic F1523),
on SemVer tags.

Committed core (10, approved 2026-12-25): F2149, F2146, F2140, F1533, F2143,
F1534, F1535, F1536, F1597, F1598. The release can close when they are done.

## 0.6 — measure and slim

Thesis: one telemetry spine, routing outcomes on record, a context ceiling that
fails, the corpus review tooling, and the lane-status spike (F1476). Runs as
three tracks: context, observability, corpus review (operator D129).

## 0.7 — the corpus improves by evidence

Thesis: the improvement loop, version 1; proposals only, nothing self-applied.
Shippable core: the internal half plus the self-check deployed (operator D122).

## 0.8 — lanes at scale

Thesis: one lane-status store if the spike passes, admission that covers every
heavy job, a GitHub budget that holds, the unattended TE runner.

## 0.9 — modules

Thesis: optional capabilities plug into a core that runs without them. Harmonic
Forge Learning is the first.

## 1.0 — gates hold in edge cases

Thesis: the known edge cases in the merge gate, hooks and command parser are
closed. A person sees what they approved, and every refusal has a code.

## 1.1 — other agents, IDEs and teams

Thesis: forge's lanes work with other coding agents and from the IDE a developer
already has (epic F2180), and a team can take it on.
