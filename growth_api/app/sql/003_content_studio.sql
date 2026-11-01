-- v3: content studio batches + scheduled posting
CREATE TABLE IF NOT EXISTS content_batches (
  id         BIGSERIAL PRIMARY KEY,
  topic      TEXT NOT NULL,
  angle      TEXT,
  created_at TIMESTAMPTZ DEFAULT now()
);
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS batch_id BIGINT REFERENCES content_batches(id);
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS scheduled_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_drafts_batch ON drafts(batch_id);
CREATE INDEX IF NOT EXISTS idx_drafts_status_channel ON drafts(status, channel);
