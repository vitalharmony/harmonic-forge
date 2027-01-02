# harmonic-forge roadmap

Forge's releases, one thesis each. Milestones own release membership; this
file owns what each release means. `drift_check.py` fails when an open
version-shaped milestone has no `## <version>` section here
(harmonic-forge#1382).

## Scheme

| Item | Rule |
|---|---|
| Versioning | SemVer `x.y.z`. An `x.y` is a forge release and may break contracts; a patch is optional. After `x.9` comes the next whole number: `1.0` follows `0.9`. `1.0` is only the next number and promises no stability. |
| Milestones | Bare numbers (`0.3`, `0.4`), and every issue is in one of them (R-0485). If none fits, a new one is proposed at the end of this page, with a thesis. The lowest open number is the current release (R-0404). |
| Version source | The annotated tag `vx.y.0`. No `VERSION` file, no per-commit bump. |
| Coupling to CymaGraph | None. Forge's series is independent of hrse's (operator decision 184). |
| Cadence | A thesis per release, a soft box of 3 to 4 weeks. Unfinished issues move to a numbered release the operator names at close. |
| Parking | `Later` is an intake tray, only for an issue whose release cannot be told at filing. It never takes an epic, a child of an epic, or work the operator has approved. The filing says what is missing and who decides (`--deferral-trigger`, `--deferral-owner`, R-0352), and owes no handoff. It is reviewed at every release close. A filing into a future numbered release uses the same pair. Only when the operator asks for the handoff early does it keep the handoff owed, with `--parked-with-handoff "<reason>"`, the handoff's `--milestone-ack` (harmonic-forge#1749). |

## Capabilities

A capability spans releases. Its table of pieces is approved by the operator
before its issues are filed (R-0485), and it gets one row here.

| Capability | What ships, by release |
|---|---|
| Harmonic Forge Learning and modules (F2153) | 0.5: a core that runs without learning (the pilot guards for the costliest repeat mistakes were dropped, F1791). 0.6: a module can be switched on and off. 0.9: lessons are stored and approved by the operator, then delivered to every new session. |

## 0.3 — precheck enforcement

The first tagged release (`v0.3.0`, above the hand-kept "Draft v0.2"). Thesis:
a gated step is prechecked mechanically before it runs, never tried and
failed (R-0419). Its first content is the precheck-enforcement issues
(F1291, F1292, F1293 and their follow-ups).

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

**Shipped 2026-12-29** as `v0.5.0` ([release notes](../release-notes/v0.5.0.md)):
69 issues closed in milestone 0.5 (55 completed, 14 not planned), the whole
committed core among the completed.

## 0.6 — measure and slim

Thesis: one telemetry spine, routing outcomes on record, a context ceiling that
fails, and the corpus review tooling. Runs as three tracks: context,
observability, corpus review (operator D129). The lane-status spike (F1476)
closed as not planned on 2026-12-29: lane status comes from GitHub comments
(F1871).

Committed core (10, approved 2026-12-29): F2260, F1778, F1779, F2286, F2045,
F2052, F1788, F1789, F2203, F2204. The release can close when they are done.
The release also waits for F2206, F2207, F2208, F2209 and F2210 (approved 2027-01-01).

## 0.7 — the corpus improves by evidence

Thesis: the improvement loop, version 1; proposals only, nothing self-applied.
Shippable core: the internal half plus the self-check deployed (operator D122).

Depends on the telemetry redesign, which must be charted before 0.7 starts: the
improvement loop needs F1855.

## 0.8 — lanes at scale

Thesis: lane status derived from GitHub comments, admission that covers every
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
