-- v2: creator affiliate program, user referrals, payments, launch tracker, partners

ALTER TABLE drafts DROP CONSTRAINT IF EXISTS drafts_kind_check;
ALTER TABLE drafts ADD CONSTRAINT drafts_kind_check
  CHECK (kind IN ('outreach','followup','activation','content','reply','affiliate','partner','launch'));

CREATE TABLE IF NOT EXISTS affiliates (
  id              BIGSERIAL PRIMARY KEY,
  contact_id      BIGINT REFERENCES contacts(id),
  name            TEXT NOT NULL,
  email           TEXT NOT NULL UNIQUE,
  platform        TEXT,
  channel_url     TEXT,
  audience_size   INTEGER,
  code            TEXT UNIQUE,                 -- vyomquant.in link code, e.g. ravi-trades
  rate_override   NUMERIC(5,2),                -- fixed % from the signed contract; NULL = tiered 20/30/40
  status          TEXT NOT NULL DEFAULT 'applied'
                  CHECK (status IN ('applied','invited','active','paused','terminated','declined')),
  token           TEXT UNIQUE,                 -- private dashboard + contract link
  contract_version TEXT,
  contract_accepted_at TIMESTAMPTZ,
  contract_accepted_name TEXT,
  contract_accepted_ip_hash TEXT,
  payout_method   TEXT,                        -- 'UPI' / 'bank' (collect details out of band)
  pan_provided    BOOLEAN DEFAULT false,       -- needed for TDS; store the document elsewhere
  notes           TEXT,
  created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS clicks (
  id          TEXT PRIMARY KEY,                -- random click id passed to the app as vq_click
  kind        TEXT NOT NULL CHECK (kind IN ('affiliate','referral')),
  code        TEXT NOT NULL,
  utm_content TEXT,                            -- which video / post (creator adds ?c=video-slug)
  ip_hash     TEXT,
  ua_hash     TEXT,
  created_at  TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_clicks_code ON clicks(code, created_at);

-- One attribution per user, set at signup, never overwritten.
CREATE TABLE IF NOT EXISTS attributions (
  user_email     TEXT PRIMARY KEY,
  kind           TEXT NOT NULL CHECK (kind IN ('affiliate','referral')),
  affiliate_id   BIGINT REFERENCES affiliates(id),
  referrer_email TEXT,
  code           TEXT NOT NULL,
  click_id       TEXT,
  utm_content    TEXT,
  status         TEXT NOT NULL DEFAULT 'valid' CHECK (status IN ('valid','flagged','rejected')),
  flag_reason    TEXT,
  attributed_at  TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS payments (
  payment_id  TEXT PRIMARY KEY,
  user_email  TEXT NOT NULL,
  amount_inr  NUMERIC(12,2) NOT NULL,          -- net of GST, after discounts
  plan        TEXT,
  paid_at     TIMESTAMPTZ DEFAULT now(),
  refunded_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS commissions (
  id           BIGSERIAL PRIMARY KEY,
  affiliate_id BIGINT NOT NULL REFERENCES affiliates(id),
  payment_id   TEXT NOT NULL,
  user_email   TEXT NOT NULL,
  base_inr     NUMERIC(12,2) NOT NULL,
  rate_pct     NUMERIC(5,2) NOT NULL,
  amount_inr   NUMERIC(12,2) NOT NULL,         -- negative for a clawback adjustment
  status       TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending','payable','paid','clawed_back','adjustment')),
  payout_id    BIGINT,
  created_at   TIMESTAMPTZ DEFAULT now(),
  UNIQUE (payment_id, status)
);

CREATE TABLE IF NOT EXISTS payouts (
  id           BIGSERIAL PRIMARY KEY,
  affiliate_id BIGINT NOT NULL REFERENCES affiliates(id),
  period       TEXT NOT NULL,                  -- e.g. 2026-10
  gross_inr    NUMERIC(12,2) NOT NULL,
  tds_inr      NUMERIC(12,2) NOT NULL DEFAULT 0,
  net_inr      NUMERIC(12,2) NOT NULL,
  status       TEXT NOT NULL DEFAULT 'to_pay' CHECK (status IN ('to_pay','paid','held')),
  reference    TEXT,                           -- UPI / bank UTR
  created_at   TIMESTAMPTZ DEFAULT now(),
  paid_at      TIMESTAMPTZ,
  UNIQUE (affiliate_id, period)
);

-- User-to-user referral program
CREATE TABLE IF NOT EXISTS referral_codes (
  user_email TEXT PRIMARY KEY,
  code       TEXT NOT NULL UNIQUE,
  created_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS referral_rewards (
  id             BIGSERIAL PRIMARY KEY,
  referrer_email TEXT NOT NULL,
  referee_email  TEXT NOT NULL UNIQUE,
  payment_id     TEXT,
  reward         TEXT NOT NULL,                -- e.g. referrer_free_month
  status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','ready','applied','void','capped')),
  eligible_at    TIMESTAMPTZ,
  applied_at     TIMESTAMPTZ,
  created_at     TIMESTAMPTZ DEFAULT now()
);

-- Launch platforms + directories + communities tracker
CREATE TABLE IF NOT EXISTS launch_platforms (
  slug        TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  url         TEXT,
  category    TEXT NOT NULL,                   -- launch | directory | ai_directory | india | community | review | crypto | competitor_alt
  priority    INTEGER NOT NULL DEFAULT 2,      -- 1 = do first
  wave        INTEGER NOT NULL DEFAULT 1,      -- launch-week sequencing
  status      TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo','ready','submitted','live','skipped')),
  needs       TEXT,
  notes       TEXT,
  submitted_at TIMESTAMPTZ,
  listing_url TEXT
);

CREATE TABLE IF NOT EXISTS launch_kit (
  id         INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  kit        JSONB NOT NULL,
  created_at TIMESTAMPTZ DEFAULT now()
);

CREATE OR REPLACE VIEW affiliate_stats AS
SELECT a.id, a.name, a.code, a.status,
  (SELECT count(*) FROM clicks c WHERE c.code=a.code AND c.kind='affiliate') AS clicks,
  (SELECT count(*) FROM attributions t WHERE t.affiliate_id=a.id AND t.status='valid') AS signups,
  (SELECT count(DISTINCT p.user_email) FROM payments p JOIN attributions t ON t.user_email=p.user_email
     WHERE t.affiliate_id=a.id AND t.status='valid' AND p.refunded_at IS NULL) AS paid_users,
  (SELECT count(DISTINCT p.user_email) FROM payments p JOIN attributions t ON t.user_email=p.user_email
     WHERE t.affiliate_id=a.id AND t.status='valid' AND p.refunded_at IS NULL
       AND p.paid_at > now() - interval '35 days') AS active_paid_users,
  coalesce((SELECT sum(amount_inr) FROM commissions k WHERE k.affiliate_id=a.id AND k.status IN ('pending')),0) AS pending_inr,
  coalesce((SELECT sum(amount_inr) FROM commissions k WHERE k.affiliate_id=a.id AND k.status IN ('payable','adjustment') AND k.payout_id IS NULL),0) AS payable_inr,
  coalesce((SELECT sum(net_inr) FROM payouts o WHERE o.affiliate_id=a.id AND o.status='paid'),0) AS paid_out_inr
FROM affiliates a;
