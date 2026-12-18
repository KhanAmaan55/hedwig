-- 0025 — Indexes the retention job needs (HRD-03, docs/30 §4, docs/05 §7).
--
-- Removing an old event means first removing what points at it, and removing an old appraisal
-- means checking no kept mood still points at it. Without these, each check scans a whole
-- table per row: fine at a thousand rows, minutes at a year's worth. Indexes only; no data
-- changes.

CREATE INDEX idx_processed_event_event ON processed_event (event_id);
CREATE INDEX idx_dead_letter_event ON event_dead_letter (event_id);
CREATE INDEX idx_emotion_history_appraisal ON emotion_history (appraisal_id)
    WHERE appraisal_id IS NOT NULL;
CREATE INDEX idx_memory_access_time ON memory_access (accessed_at);
