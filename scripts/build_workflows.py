"""Generates importable n8n workflows into n8n/workflows/.

n8n only orchestrates (schedules, triggers, third-party calls); all business logic lives in
growth-api so it can be tested and versioned. Re-run after editing: python scripts/build_workflows.py
"""
import hashlib
import json
import pathlib
import uuid

OUT = pathlib.Path(__file__).resolve().parents[1] / "n8n" / "workflows"
API = "={{$env.GROWTH_API_URL}}"
KEY_HDR = {"parameters": [{"name": "x-api-key", "value": "={{$env.GROWTH_API_KEY}}"}]}
TG = "=https://api.telegram.org/bot{{$env.TELEGRAM_BOT_TOKEN}}/sendMessage"
APPROVALS = "${$env.GROWTH_PUBLIC_URL}/approvals"


class WF:
    def __init__(self, name):
        self.name, self.nodes, self.conns, self.x = name, [], {}, 0

    def add(self, name, type_, params, version=1, after=None, branch=0, extra=None):
        self.x += 240
        node = {"id": str(uuid.uuid4()), "name": name, "type": type_, "typeVersion": version,
                "position": [self.x, 300 + 160 * branch], "parameters": params}
        node.update(extra or {})
        self.nodes.append(node)
        if after:
            src, out = (after, 0) if isinstance(after, str) else after
            outs = self.conns.setdefault(src, {"main": []})["main"]
            while len(outs) <= out:
                outs.append([])
            outs[out].append({"node": name, "type": "main", "index": 0})
        return name

    def cron(self, name, expr):
        return self.add(name, "n8n-nodes-base.scheduleTrigger",
                        {"rule": {"interval": [{"field": "cronExpression", "expression": expr}]}}, 1.2)

    def api(self, name, method, path, after, body=None, query=None):
        p = {"method": method, "url": f"{API}{path}", "sendHeaders": True, "headerParameters": KEY_HDR,
             "options": {"timeout": 300000}}
        if body is not None:
            p.update(sendBody=True, specifyBody="json", jsonBody=body)
        if query:
            p.update(sendQuery=True, queryParameters={"parameters": [{"name": k, "value": v} for k, v in query.items()]})
        return self.add(name, "n8n-nodes-base.httpRequest", p, 4.2, after)

    def http(self, name, method, url, after, body=None, headers=None):
        p = {"method": method, "url": url, "options": {}}
        if headers:
            p.update(sendHeaders=True, headerParameters={"parameters": [{"name": k, "value": v} for k, v in headers.items()]})
        if body is not None:
            p.update(sendBody=True, specifyBody="json", jsonBody=body)
        return self.add(name, "n8n-nodes-base.httpRequest", p, 4.2, after)

    def code(self, name, js, after):
        return self.add(name, "n8n-nodes-base.code", {"jsCode": js}, 2, after)

    def notify(self, name, text_expr, after, chat="={{$env.TELEGRAM_FOUNDER_CHAT_ID}}"):
        body = "={{ JSON.stringify({chat_id: " + chat.strip("={}").strip() + ", text: " + text_expr + ", disable_web_page_preview: true}) }}"
        return self.http(name, "POST", TG, after, body)

    def save(self, fname):
        # Stable id per file: re-importing updates the workflow instead of creating a duplicate.
        wid = hashlib.sha256(fname.encode()).hexdigest()
        wid = "".join("abcdefghijklmnopABCDEFGHIJKLMNOP"[int(c, 16) + (16 if i % 2 else 0)] for i, c in enumerate(wid[:16]))
        data = {"id": wid, "name": self.name, "nodes": self.nodes, "connections": self.conns,
                "settings": {"executionOrder": "v1", "timezone": "Asia/Kolkata"}, "active": False}
        (OUT / fname).write_text(json.dumps(data, indent=2))


def main():
    OUT.mkdir(parents=True, exist_ok=True)

    # 01 Creator discovery: YouTube -> score -> CRM
    w = WF("01 Creator discovery (YouTube -> CRM)")
    t = w.cron("Every Monday 09:00", "0 9 * * 1")
    qs = w.code("Search queries", """const queries = [
 'crypto algo trading india', 'delta exchange options strategy', 'crypto futures strategy hindi',
 'tradingview pine script crypto strategy', 'python crypto backtesting', 'bitcoin options selling india',
 'coindcx futures trading strategy', 'crypto trading bot tutorial hindi', 'crypto tax india tds explained',
 'bitcoin trading strategy hindi', 'option chain crypto delta exchange hindi', 'backtesting strategy hindi',
 'algo trading python hindi', 'tradingview indicator hindi crypto',
 'ccxt python crypto trading bot', 'vectorbt backtesting tutorial', 'machine learning crypto trading strategy',
 'crypto grid bot strategy explained', 'freqtrade strategy tutorial'];
return queries.map(q => ({json: {q}}));""", t)
    s = w.http("YouTube search channels", "GET",
               "=https://www.googleapis.com/youtube/v3/search?part=snippet&type=channel&regionCode=IN&maxResults=25"
               "&q={{encodeURIComponent($json.q)}}&key={{$env.YOUTUBE_API_KEY}}", qs)
    ids = w.code("Unique channel ids (batches of 50)", """const ids = [...new Set($input.all().flatMap(i => (i.json.items||[]).map(x => x.snippet.channelId)))];
const out = []; for (let i = 0; i < ids.length; i += 50) out.push({json: {ids: ids.slice(i, i+50).join(',')}});
return out;""", s)
    ch = w.http("YouTube channel details", "GET",
                "=https://www.googleapis.com/youtube/v3/channels?part=snippet,statistics&id={{$json.ids}}&key={{$env.YOUTUBE_API_KEY}}", ids)
    prof = w.code("Map to creator profiles", """const emailRe = /[A-Z0-9._%+-]+@[A-Z0-9.-]+\\.[A-Z]{2,}/i;
const profiles = $input.all().flatMap(i => (i.json.items||[])).map(c => {
  const d = c.snippet.description || '';
  const subs = parseInt(c.statistics?.subscriberCount || '0');
  return { name: c.snippet.title, channel_url: 'https://youtube.com/channel/' + c.id, platform: 'youtube',
    email: (d.match(emailRe)||[null])[0], audience_size: subs,
    language: /[\\u0900-\\u097F]/.test(d + c.snippet.title) ? 'hi' : 'en', description: d.slice(0, 1500) };
}).filter(p => p.audience_size >= 1000 && p.audience_size <= 100000);
return [{json: {profiles}}];""", ch)
    ing = w.api("Score + save to CRM", "POST", "/creators/ingest", prof, body="={{ JSON.stringify($json.profiles) }}")
    w.notify("Tell founder", "`Creator discovery: ${$json.added} new, ${$json.skipped} known`", ing)
    w.save("01_creator_discovery.json")

    # 02 Outreach drafting
    w = WF("02 Outreach drafts (weekdays)")
    t = w.cron("Weekdays 10:00", "0 10 * * 1-5")
    d = w.api("Draft due outreach + follow-ups", "POST", "/outreach/draft-due", t, query={"limit": "15"})
    w.notify("Approval ping", "`${$json.drafted} outreach drafts waiting: " + APPROVALS + "`", d)
    w.save("02_outreach_drafts.json")

    # 03 Sender
    w = WF("03 Send approved emails (hourly, capped)")
    t = w.cron("Hourly 10-18 weekdays", "0 10-18 * * 1-5")
    w.api("Send approved", "POST", "/send/approved", t)
    w.save("03_sender.json")

    # 04 Lifecycle activation
    w = WF("04 Lifecycle nudges (daily)")
    t = w.cron("Daily 11:00", "0 11 * * *")
    a = w.api("Build activation drafts", "POST", "/activation/run", t)
    w.notify("Summary", "`Lifecycle drafts: ${JSON.stringify($json.created)}`", a)
    w.save("04_lifecycle.json")

    # 05 Content engine
    w = WF("05 Content engine (Mon/Wed/Fri)")
    t = w.cron("Mon/Wed/Fri 08:00", "0 8 * * 1,3,5")
    topic = w.code("Pick topic", """const topics = [
 'Why most crypto backtests lie: overfitting explained with one example',
 'Fees and slippage: how a profitable-looking backtest turns negative',
 'How 1% TDS and 30% tax change the math of high-frequency crypto trading in India',
 'Paper trading first: what a 2-week paper run tells you that a backtest cannot',
 'Position sizing basics for crypto derivatives traders',
 'Reading a Signal Trace: why did this strategy take this trade?',
 'Walk-forward testing vs a single backtest',
 'What an ML signal (XGBoost) can and cannot do in a trading strategy',
 'Drawdown is the number that matters: how to read it honestly',
 'Building a rule-based strategy visually without code',
 'Using an ML model as a filter, not a crystal ball: XGBoost in a visual strategy',
 'One strategy, many exchanges: what changes between venues (fees, liquidity, funding)',
 'API key safety: trade-only keys, IP whitelists and reading your security log',
 'Risk settings that matter: position size, max exposure, daily drawdown stop',
 'Strategy marketplaces: how to judge a strategy before you subscribe'];
const week = Math.floor(Date.now() / (7*864e5)); const day = new Date().getDay();
return [{json: {topic: topics[(week*3 + day) % topics.length]}}];""", t)
    c = w.api("Draft posts", "POST", "/content/draft", topic,
              body="={{ JSON.stringify({topic: $json.topic, channels: ['x','linkedin','telegram','discord','facebook','instagram','threads','youtube_short','reels','reddit','quora']}) }}")
    w.notify("Approval ping", "`New content drafts: " + APPROVALS + "`", c)
    w.save("05_content_engine.json")

    # 06 Publisher (Telegram channel)
    w = WF("06 Publish approved posts (Telegram)")
    t = w.cron("Every 2 hours 9-21", "0 9-21/2 * * *")
    g = w.api("Get approved telegram posts", "GET", "/content/approved", t, query={"channel": "telegram"})
    f = w.add("Has post?", "n8n-nodes-base.if", {"conditions": {"options": {"caseSensitive": True, "typeValidation": "loose"},
              "combinator": "and", "conditions": [{"leftValue": "={{$json.id}}", "rightValue": "",
              "operator": {"type": "number", "operation": "exists", "singleValue": True}}]}}, 2, g)
    p = w.notify("Post to channel", "$json.body", (f, 0), chat="={{$env.TELEGRAM_CHANNEL_ID}}")
    w.api("Mark published", "POST", "/content/{{$('Has post?').item.json.id}}/published", p)
    w.save("06_publisher_telegram.json")

    # 07 Reply handling
    w = WF("07 Inbound replies (IMAP)")
    tr = w.add("New email in outreach inbox", "n8n-nodes-base.emailReadImap",
               {"mailbox": "INBOX", "postProcessAction": "read", "options": {}}, 2)
    cl = w.api("Classify + update CRM", "POST", "/replies/classify", tr,
               body="={{ JSON.stringify({from_email: ($json.from.match(/<(.+)>/)||[null,$json.from])[1], text: $json.textPlain || $json.text || ''}) }}")
    hot = w.add("Interested or question?", "n8n-nodes-base.if", {"conditions": {"options": {"caseSensitive": True, "typeValidation": "loose"},
                "combinator": "or", "conditions": [
                    {"leftValue": "={{$json.intent}}", "rightValue": "interested", "operator": {"type": "string", "operation": "equals"}},
                    {"leftValue": "={{$json.intent}}", "rightValue": "question", "operator": {"type": "string", "operation": "equals"}}]}}, 2, cl)
    w.notify("Hot lead alert", "`🔥 ${$json.intent}: ${$json.summary}\\nReply draft ready: " + APPROVALS + "`", (hot, 0))
    w.save("07_replies.json")

    # 08 Weekly report
    w = WF("08 Weekly growth report")
    t = w.cron("Monday 08:30", "30 8 * * 1")
    r = w.api("Compute + write report", "POST", "/report/weekly", t)
    w.notify("Send to founder", "`📊 Weekly growth brief\\n\\n${$json.narrative}`", r)
    w.save("08_weekly_report.json")

    # 09 Social publishers: one workflow per auto channel
    def publisher(fname, title, channel, post_node):
        w = WF(title)
        t = w.cron("Every 2 hours 9-21", "15 9-21/2 * * *")
        g = w.api("Get approved posts", "GET", "/content/approved", t, query={"channel": channel})
        f = w.add("Has post?", "n8n-nodes-base.if", {"conditions": {"options": {"caseSensitive": True, "typeValidation": "loose"},
                  "combinator": "and", "conditions": [{"leftValue": "={{$json.id}}", "rightValue": "",
                  "operator": {"type": "number", "operation": "exists", "singleValue": True}}]}}, 2, g)
        p = post_node(w, (f, 0))
        w.api("Mark published", "POST", "/content/{{$('Has post?').item.json.id}}/published", p)
        w.save(fname)

    publisher("09a_publish_x.json", "09a Publish approved posts: X", "x",
              lambda w, after: w.add("Post to X", "n8n-nodes-base.twitter",
                                     {"text": "={{$json.body.slice(0, 280)}}", "additionalFields": {}}, 2, after))
    publisher("09b_publish_linkedin.json", "09b Publish approved posts: LinkedIn", "linkedin",
              lambda w, after: w.add("Post to LinkedIn", "n8n-nodes-base.linkedIn",
                                     {"postAs": "person", "person": "", "text": "={{$json.body}}", "additionalFields": {}}, 1, after))
    publisher("09c_publish_facebook.json", "09c Publish approved posts: Facebook Page", "facebook",
              lambda w, after: w.http("Post to Facebook Page", "POST",
                                      "=https://graph.facebook.com/{{$env.FB_GRAPH_VERSION}}/{{$env.FB_PAGE_ID}}/feed", after,
                                      body="={{ JSON.stringify({message: $json.body, access_token: $env.FB_PAGE_TOKEN}) }}"))
    publisher("09d_publish_discord.json", "09d Publish approved posts: Discord", "discord",
              lambda w, after: w.http("Post to Discord", "POST", "={{$env.DISCORD_WEBHOOK_URL}}", after,
                                      body="={{ JSON.stringify({content: $json.body.slice(0, 1990)}) }}"))
    publisher("09e_publish_devto.json", "09e Publish approved articles: Dev.to", "devto",
              lambda w, after: w.http("Publish on Dev.to", "POST", "https://dev.to/api/articles", after,
                                      body="={{ JSON.stringify({article: {title: $json.subject, body_markdown: $json.body, published: true, tags: ['trading','python','backtesting','crypto']}}) }}",
                                      headers={"api-key": "={{$env.DEVTO_API_KEY}}"}))

    # 10 Monthly creator payouts
    w = WF("10 Creator payouts (monthly)")
    t = w.cron("1st of month 09:00", "0 9 1 * *")
    r = w.api("Compute payouts + statements", "POST", "/payouts/run", t)
    w.notify("Pay list", "`💸 Creator payouts ${$json.period}: ${$json.payouts.length} creators, ₹${$json.payouts.reduce((s,p)=>s+p.gross-p.tds,0).toFixed(2)} net. Statements in approvals; pay + mark paid: ${$env.GROWTH_PUBLIC_URL}/admin/payouts`", r)
    w.save("10_creator_payouts.json")

    # 11 Creator nudges
    w = WF("11 Creator program nudges (daily)")
    t = w.cron("Daily 12:00", "0 12 * * *")
    w.api("Contract reminders + content ideas", "POST", "/affiliates/nudges", t)
    w.save("11_creator_nudges.json")

    # 12 Launch reminders
    w = WF("12 Launch platforms reminder (weekly)")
    t = w.cron("Monday 09:15", "15 9 * * 1")
    n = w.api("Next platforms", "GET", "/launch/next", t, query={"limit": "6"})
    j = w.code("Format list", """const items = $input.all().map(i => i.json).filter(x => x.slug);
return [{json: {text: items.length ? '🚀 Launch tasks this week:\n' + items.map(x => `• ${x.name} (${x.category}) ${x.url}${x.needs ? ' — needs: ' + x.needs : ''}`).join('\n') : '🚀 Launch list complete'}}];""", n)
    w.notify("Send list", "$json.text + `\nTracker + copy kit: ${$env.GROWTH_PUBLIC_URL}/admin/launch`", j)
    w.save("12_launch_reminders.json")

    # 13 Partners + SEO comparison pages
    w = WF("13 Partners + comparison pages (weekly)")
    t = w.cron("Tuesday 10:30", "30 10 * * 2")
    p = w.api("Draft partner pitches", "POST", "/partners/draft", t, query={"limit": "3"})
    w.api("Draft next comparison page", "POST", "/content/comparison", p)
    w.save("13_partners_comparisons.json")

    # 14 Nightly SaaS reconciliation (R5.3). Every cron expression here is read in
    # Asia/Kolkata (settings.timezone, and GENERIC_TIMEZONE on the container); the backup window
    # is scheduled in UTC in two different places. The dump is the backup container's sleep loop
    # in docker-compose.lean.yml (75600s past midnight = 21:00 UTC), and the S3 upload is the one
    # growth_crontab entry, 0 22 * * *. That is 02:30 and 03:30 IST. 05:00 IST is 23:30 UTC, so
    # this starts 90 minutes after the upload begins, and finishes long before the earliest
    # daytime workflow (05 content engine, 08:00 IST).
    w = WF("14 SaaS reconciliation (daily)")
    t = w.cron("Daily 05:00", "0 5 * * *")
    r = w.api("Reconcile against SaaS", "POST", "/saas/reconcile", t)
    # Reads the report rather than deciding anything: R5.4 writes one divergence row per
    # differing measure, so the list length is the count. A reply this cannot read becomes -1,
    # which the gate below treats as worth saying out loud, because silence from this workflow
    # has to mean "no divergence" and never "the response shape changed".
    c = w.code("Count divergences", """const items = $input.all();
const r = items.length ? (items[0].json || {}) : {};
const rows = Array.isArray(r.divergences) ? r.divergences : null;
const n = rows ? rows.length : Number(r.divergences ?? r.divergence_count ?? NaN);
const count = Number.isFinite(n) ? n : -1;
const named = rows ? rows.map(d => d.measure || d.name).filter(Boolean).join(', ') : '';
const text = count < 0 ? '\u26a0\ufe0f SaaS reconciliation ran, but its reply could not be read'
  : `\u26a0\ufe0f SaaS reconciliation: ${count} divergence${count === 1 ? '' : 's'}${named ? ' \u2014 ' + named : ''}`;
return [{json: {count, text}}];""", r)
    # Above zero, or unreadable. A nightly "0 divergences" message would train the reader to
    # ignore the channel, which is what makes the alert worthless on the day it is not zero.
    f = w.add("Any divergence?", "n8n-nodes-base.if", {"conditions": {"options": {"caseSensitive": True, "typeValidation": "loose"},
              "combinator": "or", "conditions": [
                  {"leftValue": "={{$json.count}}", "rightValue": 0, "operator": {"type": "number", "operation": "gt"}},
                  {"leftValue": "={{$json.count}}", "rightValue": 0, "operator": {"type": "number", "operation": "lt"}}]}}, 2, c)
    w.notify("Divergence alert", "$json.text + `\\n${$env.GROWTH_PUBLIC_URL}/admin/reconciliation`", (f, 0))
    w.save("14_saas_reconcile.json")

    # 15 Deferred commission retry. Hourly rather than daily: a deferred commission is money a
    # creator is owed, and it should not wait up to 24 hours for a referral_linked event that
    # arrived five minutes late. :40 keeps it clear of 03 and 06 at :00 and 09a-e at :15.
    # No notification on purpose: 24 "nothing deferred" messages a day is the same alert
    # fatigue 14 avoids, and what the run found belongs on /admin/reconciliation.
    w = WF("15 Deferred commission retry (hourly)")
    t = w.cron("Hourly at :40", "40 * * * *")
    w.api("Retry deferred", "POST", "/commissions/retry-deferred", t)
    w.save("15_commission_retry.json")

    # 16 Background work. The driver for everything the Growth OS expansion added: without this
    # workflow active, `jobs` rows accumulate in 'queued' forever, no task deadline warning is
    # ever sent, and no media or publishing stage runs. It is the one workflow whose absence is
    # silent -- the others fail visibly or notify -- so it is the first to activate after import.
    #
    # One workflow for both endpoints rather than two schedules, and in this order, because the
    # order is load-bearing: the sweep writes notifications, and a notification whose category
    # has email enabled enqueues a `notification_email` job. Sweeping first means that email
    # leaves in the same cycle instead of waiting fifteen minutes for the next tick.
    #
    # Fifteen minutes is therefore also the precision of a deadline warning: the "24 hours
    # before" warning lands within fifteen minutes of that mark, not at the second.
    # `task_deadline_alerts` is keyed on (task, threshold, deadline), so running more often
    # costs queries and sends nothing twice.
    #
    # :05/:20/:35/:50 keeps it clear of every other schedule in this file -- :00 (03 sender,
    # 06 publisher), :15 (09a-e publishers, 12 launch) and :40 (15 commission retry). On a 2 GB
    # instance shared with PostgreSQL, Caddy and n8n, two workflows starting in the same minute
    # is worth avoiding.
    w = WF("16 Background work (every 15 minutes)")
    t = w.cron("Every 15 minutes at :05", "5,20,35,50 * * * *")
    sweep = w.api("Task deadline sweep", "POST", "/tasks/deadline-sweep", t)
    tick = w.api("Run queued jobs", "POST", "/jobs/run", sweep)
    # Only speaks when a job has exhausted its retries. A job that failed once is already
    # scheduled to try again with backoff, and announcing that would be noise; a job in 'failed'
    # has stopped on its own and needs somebody to look at /admin/jobs. The same reasoning as
    # workflow 14's gate, for the same reason -- an alert that fires nightly is an alert nobody
    # reads.
    gate = w.add("Anything gave up?", "n8n-nodes-base.if",
                 {"conditions": {"options": {"caseSensitive": True, "typeValidation": "loose"},
                  "combinator": "and", "conditions": [
                      {"leftValue": "={{$json.failed}}", "rightValue": 0,
                       "operator": {"type": "number", "operation": "gt"}}]}}, 2, tick)
    w.notify("Failed job alert",
             "`\u26a0\ufe0f ${$json.failed} background job(s) gave up after their retries"
             "`+`\\n${$env.GROWTH_PUBLIC_URL}/admin/jobs`", (gate, 0))
    w.save("16_background_work.json")

    # 17 Crypto news intelligence ingestion (every 10 minutes).
    # Downstream clustering, categorization, scoring, verification and snapshots run automatically
    # via the durable PostgreSQL job queue (chained from ingest and ticked by workflow 16).
    w = WF("17 Crypto news intelligence (every 10 minutes)")
    t = w.cron("Every 10 minutes", "*/10 * * * *")
    w.api("Ingest crypto news", "POST", "/crypto-news/ingest", t)
    w.save("17_crypto_news.json")

    print("written:", sorted(p.name for p in OUT.glob("*.json")))


if __name__ == "__main__":
    main()
