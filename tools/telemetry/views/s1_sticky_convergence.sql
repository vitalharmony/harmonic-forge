-- S1: sticky-wicket convergence baseline (harmonic-forge#1735 AC5).
--
-- Input: `events` (sticky.round, sticky.due, sticky.invoked, sticky.verdict,
-- registered by tools/telemetry/sticky_report.py) and `split` (one row: the
-- --split-at commit time, or NULL).
--
-- Readings: per (repo, issue, source) only the newest EXTRACTOR_VERSION is
-- kept, so a version bump is a new reading and every older one drops out
-- (an invocation renumbered by a detection fix never lingers beside its new
-- number); within it, the newest reading per comment, event type and suffix. Verdicts: the thread-derived (`gh-thread`) verdict is counted; an
-- `advisory` verdict written by `sticky_receipt.record` is used only for a
-- comment the extractor has not read yet (joined on comment_id).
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

-- Pass-1 finding: within the newest version, a gh-thread issue keeps only its
-- newest extraction snapshot (sticky_events._snapshot), so a verdict a later
-- extraction no longer emits (deleted, renumbered, edited) is never counted.
CREATE OR REPLACE VIEW sticky_latest AS
WITH v AS (
    SELECT *, max(version_n) OVER (PARTITION BY repo, issue, source) AS newest_n FROM events
),
cur AS (SELECT * FROM v WHERE version_n = newest_n),
snap AS (
    SELECT repo, issue, source, arg_max(snapshot, extracted_at) AS newest_snap
    FROM cur WHERE snapshot IS NOT NULL GROUP BY repo, issue, source
)
SELECT * FROM (
    SELECT c.*,
           row_number() OVER (
               PARTITION BY c.repo, c.issue, c.comment_id, c.event_type, c.suffix, c.source
               ORDER BY c.ts DESC) AS rn
    FROM cur c LEFT JOIN snap s ON s.repo = c.repo AND s.issue = c.issue AND s.source = c.source
    WHERE c.snapshot IS NULL OR c.snapshot = s.newest_snap
) WHERE rn = 1;

CREATE OR REPLACE VIEW sticky_rounds AS
SELECT repo, issue, comment_id, ts, round_kind, is_pass
FROM sticky_latest WHERE event_type = 'sticky.round' AND source = 'gh-thread';

-- Pass-1 finding: invocations are numbered here, in thread order across both
-- sources, never by an advisory's own count (the receipt's history length),
-- so an advisory verdict joins its own epoch's due or none.
CREATE OR REPLACE VIEW sticky_verdicts AS
SELECT repo, issue, comment_id, ts,
       row_number() OVER (PARTITION BY repo, issue ORDER BY comment_id) AS invocation_n,
       verdict, round_count_at_invocation, source
FROM (
SELECT repo, issue, comment_id, ts, verdict, round_count_at_invocation, source
FROM sticky_latest WHERE event_type = 'sticky.verdict' AND source = 'gh-thread'
UNION ALL
SELECT a.repo, a.issue, a.comment_id, a.ts, a.verdict,
       a.round_count_at_invocation, a.source
FROM sticky_latest a
WHERE a.event_type = 'sticky.verdict' AND a.source = 'advisory'
  AND NOT EXISTS (SELECT 1 FROM sticky_latest t
                  WHERE t.event_type = 'sticky.verdict' AND t.source = 'gh-thread'
                    AND t.repo = a.repo AND t.issue = a.issue AND t.comment_id = a.comment_id)
);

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
