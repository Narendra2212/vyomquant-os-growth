-- VyomQuant Growth OS: lightweight CRM + growth data model (PostgreSQL 15+)

CREATE TABLE IF NOT EXISTS contacts (
  id            BIGSERIAL PRIMARY KEY,
  kind          TEXT NOT NULL CHECK (kind IN ('creator','partner','user','lead')),
  name          TEXT,
  email         TEXT UNIQUE,
  channel_url   TEXT UNIQUE,              -- YouTube / Telegram / X / TradingView profile
  platform      TEXT,                     -- youtube | telegram | x | tradingview | website
  audience_size INTEGER,
  language      TEXT DEFAULT 'en',
  topics        TEXT[],
  score         INTEGER DEFAULT 0,        -- 0-100 fit score
  score_reason  TEXT,
  stage         TEXT NOT NULL DEFAULT 'new'
                CHECK (stage IN ('new','researched','drafted','contacted','replied',
                                 'interested','onboarded','active','lost','do_not_contact')),
  owner_notes   TEXT,
  source        TEXT,                     -- discovery workflow, waitlist, manual, product
  created_at    TIMESTAMPTZ DEFAULT now(),
  updated_at    TIMESTAMPTZ DEFAULT now()
);

-- Consent & suppression: nothing is ever sent to an address listed here.
CREATE TABLE IF NOT EXISTS suppression (
  email      TEXT PRIMARY KEY,
  reason     TEXT NOT NULL,               -- unsubscribed | bounced | complained | manual
  created_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS consent (
  email       TEXT PRIMARY KEY,
  marketing   BOOLEAN NOT NULL DEFAULT false,
  source      TEXT,                       -- signup checkbox, waitlist form, etc.
  captured_at TIMESTAMPTZ DEFAULT now()
);

-- Every outbound message and post passes through here and needs approval.
CREATE TABLE IF NOT EXISTS drafts (
  id           BIGSERIAL PRIMARY KEY,
  kind         TEXT NOT NULL CHECK (kind IN ('outreach','followup','activation','content','reply')),
  contact_id   BIGINT REFERENCES contacts(id),
  channel      TEXT NOT NULL,             -- email | telegram | x | linkedin | blog
  subject      TEXT,
  body         TEXT NOT NULL,
  compliance   JSONB,                     -- result of compliance check
  status       TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending','approved','rejected','sent','failed','auto_approved')),
  sequence_step INTEGER DEFAULT 0,
  reviewer_note TEXT,
  created_at   TIMESTAMPTZ DEFAULT now(),
  decided_at   TIMESTAMPTZ,
  sent_at      TIMESTAMPTZ
);

-- Product events pushed from the VyomQuant backend (webhook).
CREATE TABLE IF NOT EXISTS product_events (
  id         BIGSERIAL PRIMARY KEY,
  user_email TEXT NOT NULL,
  event      TEXT NOT NULL,               -- signed_up | backtest_run | paper_deployed | live_deployed | subscribed | cancelled
  props      JSONB DEFAULT '{}'::jsonb,
  occurred_at TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_events_user ON product_events(user_email, occurred_at);
CREATE INDEX IF NOT EXISTS idx_events_event ON product_events(event, occurred_at);

-- Which lifecycle nudges a user already received (prevents repeats).
CREATE TABLE IF NOT EXISTS nudges_sent (
  user_email TEXT NOT NULL,
  nudge      TEXT NOT NULL,
  sent_at    TIMESTAMPTZ DEFAULT now(),
  PRIMARY KEY (user_email, nudge)
);

CREATE TABLE IF NOT EXISTS reports (
  id         BIGSERIAL PRIMARY KEY,
  period     TEXT NOT NULL,
  metrics    JSONB NOT NULL,
  narrative  TEXT,
  created_at TIMESTAMPTZ DEFAULT now()
);

CREATE OR REPLACE VIEW funnel_last_30d AS
SELECT
  count(DISTINCT user_email) FILTER (WHERE event='signed_up')      AS signups,
  count(DISTINCT user_email) FILTER (WHERE event='backtest_run')   AS backtested,
  count(DISTINCT user_email) FILTER (WHERE event='paper_deployed') AS paper,
  count(DISTINCT user_email) FILTER (WHERE event='subscribed')     AS paid,
  count(DISTINCT user_email) FILTER (WHERE event='live_deployed')  AS live,
  count(DISTINCT user_email) FILTER (WHERE event='cancelled')      AS cancelled
FROM product_events WHERE occurred_at > now() - interval '30 days';
