-- S1: sticky-wicket convergence baseline (harmonic-forge#1735 AC5).
--
-- Input: `events` (sticky.round, sticky.due, sticky.invoked, sticky.verdict and
-- the per-extraction sticky.snapshot marker, registered by
-- tools/telemetry/sticky_report.py) and `split` (one row: the --split-at
-- commit's UTC instant, or NULL).
--
-- Readings: per (repo, issue) only the newest EXTRACTOR_VERSION is kept, so a
-- version bump is a new reading and every older one drops out; within it, only
-- the snapshot the newest marker names. Verdicts are thread-derived
-- (`gh-thread`) only: sticky_receipt.record writes no telemetry, and its
-- recorded verdicts reach the extractor through rule 3 (comment_url).
--
-- Deletion freshness (operator D156 (a)): the view reads an issue as of its
-- newest extraction. Default extraction finds issues by activity and a comment
-- deletion is not activity, so a deleted gate or verdict comment stays counted
-- until that issue is extracted by name (`extract_threads.py --issue N`).
--
-- Unmeasured: a breaker that came due only through an `l1_post` refusal leaves
-- no thread trace, so its invocation has no sticky.due row and its lag is NULL.
--
-- Reserved for the breaker-behavior issues (A and B), not emitted yet:
-- `sticky.disagreement` (Astra and Claude disagree on a repeat fire) and
-- `reforge.epoch_started`.
--
-- AC6 reconciliation (the 52 receipt issues, extracted per issue at threads-7
-- and again at threads-8, both on 2026-12-03, with the same result with `extract_threads.py --repo R --issue N`; the issue-list
-- scan `--since` needs is refused by the session's gh shim, and the daily
-- `thread_extract_job.py` covers the rolling 30 days):
--   52 of 52 issues match the amendment's reset-aware open tail at each
--   receipt's verdict (issuecomment-7368832356), total 79, and its count of
--   earlier verdicts, with no difference of kind (a) or (b). Two misses at
--   threads-6 were detection gaps, fixed in threads-7: H2819's lead
--   `**Verdict: PATCH.**` (bold around the word), and H2324's first verdict
--   (6591937306), a rule-1 heading that states no word (recorded UNSTATED).
--
-- Reference only: the handoff's no-reset replay (108 pre-verdict rounds, a
-- 92-round open tail) and the 2026-12-02 check's rows.json (133 / 56). The
-- bar is the amendment's reset-aware open tail (79).

-- Within the newest version, an issue keeps only the events of the snapshot its
-- newest sticky.snapshot marker names (one marker per extraction, sticky-wicket
-- PATCH issuecomment-7386741163), so a verdict or round a later extraction no
-- longer finds (deleted, renumbered, edited, or a thread back to an earlier
-- state) is never counted.
CREATE OR REPLACE VIEW sticky_latest AS
WITH v AS (
    SELECT *, max(version_n) OVER (PARTITION BY repo, issue, source) AS newest_n FROM events
),
cur AS (SELECT * FROM v WHERE version_n = newest_n),
marker AS (
    SELECT repo, issue, arg_max(snapshot, extracted_at) AS newest_snap
    FROM cur WHERE event_type = 'sticky.snapshot' GROUP BY repo, issue
)
SELECT * FROM (
    SELECT c.*,
           row_number() OVER (
               PARTITION BY c.repo, c.issue, c.comment_id, c.event_type, c.suffix, c.source
               ORDER BY c.ts DESC) AS rn
    FROM cur c LEFT JOIN marker m ON m.repo = c.repo AND m.issue = c.issue
    WHERE c.event_type <> 'sticky.snapshot'
      AND (m.newest_snap IS NULL OR c.snapshot = m.newest_snap)
) WHERE rn = 1;

CREATE OR REPLACE VIEW sticky_rounds AS
SELECT repo, issue, comment_id, ts, round_kind, is_pass
FROM sticky_latest WHERE event_type = 'sticky.round' AND source = 'gh-thread';

-- Sticky-wicket PATCH: verdicts come from the thread only. The receipt's
-- recorded verdicts reach the extractor through rule 3 (its comment_url), so
-- no advisory source is needed, and invocations keep the extractor's numbering.
CREATE OR REPLACE VIEW sticky_verdicts AS
SELECT repo, issue, comment_id, ts, invocation_n, verdict, round_count_at_invocation, source
FROM sticky_latest WHERE event_type = 'sticky.verdict' AND source = 'gh-thread';

CREATE OR REPLACE VIEW sticky_due AS
SELECT repo, issue, invocation_n, comment_id AS due_comment_id, ts AS due_ts
FROM sticky_latest WHERE event_type = 'sticky.due' AND source = 'gh-thread';

-- One row per invocation: its open tail, lag from due, and the rounds that
-- followed it up to the next verdict or the PASS.
CREATE OR REPLACE VIEW s1_sticky_invocations AS
WITH v AS (
    SELECT *, lead(comment_id) OVER (PARTITION BY repo, issue ORDER BY comment_id) AS next_verdict_id
    FROM sticky_verdicts
),
pass_after AS (
    SELECT v.repo, v.issue, v.comment_id,
           min(r.comment_id) FILTER (WHERE r.is_pass) AS pass_id
    FROM v LEFT JOIN sticky_rounds r
      ON r.repo = v.repo AND r.issue = v.issue AND r.comment_id > v.comment_id
    GROUP BY v.repo, v.issue, v.comment_id
)
SELECT v.repo, v.issue, v.invocation_n, v.comment_id AS verdict_comment_id, v.verdict, v.source,
       v.ts AS invoked_ts, v.round_count_at_invocation AS open_tail,
       d.due_comment_id, d.due_ts,
       (SELECT count(*) FROM sticky_rounds r
         WHERE r.repo = v.repo AND r.issue = v.issue
           AND r.comment_id > d.due_comment_id AND r.comment_id < v.comment_id) AS lag_rounds,
       round(date_diff('second', CAST(d.due_ts AS TIMESTAMP), CAST(v.ts AS TIMESTAMP)) / 3600.0, 1)
           AS lag_hours,
       (SELECT count(*) FROM sticky_rounds r
         WHERE r.repo = v.repo AND r.issue = v.issue AND NOT r.is_pass
           AND r.comment_id > v.comment_id
           AND (v.next_verdict_id IS NULL OR r.comment_id < v.next_verdict_id)
           AND (p.pass_id IS NULL OR r.comment_id < p.pass_id)) AS rounds_after,
       CASE WHEN (SELECT ts FROM split) IS NULL THEN 'all'
            WHEN CAST(v.ts AS TIMESTAMP) < CAST((SELECT ts FROM split) AS TIMESTAMP) THEN 'before'
            ELSE 'after' END AS period
FROM v
LEFT JOIN sticky_due d ON d.repo = v.repo AND d.issue = v.issue AND d.invocation_n = v.invocation_n
LEFT JOIN pass_after p ON p.repo = v.repo AND p.issue = v.issue AND p.comment_id = v.comment_id;

-- One row per issue with at least one verdict.
CREATE OR REPLACE VIEW s1_sticky_convergence AS
WITH first_v AS (
    SELECT repo, issue, min(comment_id) AS first_id, min(ts) AS first_ts,
           count(*) AS invocations
    FROM sticky_verdicts GROUP BY repo, issue
),
edges AS (
    SELECT f.repo, f.issue,
           min(r.comment_id) FILTER (WHERE r.is_pass AND r.comment_id > f.first_id) AS pass_id,
           min(r.ts) FILTER (WHERE r.is_pass AND r.comment_id > f.first_id) AS pass_ts,
           min(r.ts) FILTER (WHERE NOT r.is_pass) AS first_fail_ts,
           count(*) FILTER (WHERE NOT r.is_pass AND r.comment_id < f.first_id) AS pre_verdict_rounds
    FROM first_v f LEFT JOIN sticky_rounds r ON r.repo = f.repo AND r.issue = f.issue
    GROUP BY f.repo, f.issue
)
SELECT f.repo, f.issue, f.invocations, f.invocations - 1 AS repeat_fires,
       e.pre_verdict_rounds,
       (SELECT open_tail FROM s1_sticky_invocations i
         WHERE i.repo = f.repo AND i.issue = f.issue ORDER BY i.verdict_comment_id DESC LIMIT 1)
           AS open_tail_at_last_verdict,
       (SELECT count(*) FROM sticky_rounds r
         WHERE r.repo = f.repo AND r.issue = f.issue AND NOT r.is_pass
           AND r.comment_id > f.first_id AND (e.pass_id IS NULL OR r.comment_id < e.pass_id))
           AS rounds_after_first_verdict,
       (SELECT sum(lag_rounds) FROM s1_sticky_invocations i
         WHERE i.repo = f.repo AND i.issue = f.issue) AS lag_rounds,
       (SELECT sum(lag_hours) FROM s1_sticky_invocations i
         WHERE i.repo = f.repo AND i.issue = f.issue) AS lag_hours,
       (SELECT count(*) FROM s1_sticky_invocations i
         WHERE i.repo = f.repo AND i.issue = f.issue AND i.due_ts IS NULL) AS unmeasured_due,
       e.pass_id IS NOT NULL AS converged,
       round(date_diff('second', CAST(e.first_fail_ts AS TIMESTAMP), CAST(e.pass_ts AS TIMESTAMP))
             / 3600.0, 1) AS hours_first_fail_to_pass,
       CASE WHEN (SELECT ts FROM split) IS NULL THEN 'all'
            WHEN CAST(f.first_ts AS TIMESTAMP) < CAST((SELECT ts FROM split) AS TIMESTAMP) THEN 'before'
            ELSE 'after' END AS period
FROM first_v f JOIN edges e ON e.repo = f.repo AND e.issue = f.issue;
