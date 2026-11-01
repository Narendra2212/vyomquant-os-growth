# VyomQuant Growth OS: Launch Runbook

A day-by-day plan from setup to a running growth machine. Tick items off as you go.

## Days 1–2: install
- [ ] VPS with Docker (2 vCPU / 4 GB). DNS A records: `growth.vyomquant.in` and `n8n.vyomquant.in` → server IP
- [ ] `./setup.sh` (creates `.env` with random secrets) → fill in keys → `./setup.sh` again
- [ ] Open n8n, create the owner account, import all `n8n/workflows/*.json`
- [ ] Open each workflow and click **Test workflow** once. Fix any node that shows a red warning
      (most likely X and LinkedIn: attach credentials, pick your LinkedIn profile)
- [ ] Keep all workflows **inactive** until Day 3
- [ ] `curl -X POST -H "x-api-key: …" https://growth.vyomquant.in/launch/kit` → review the copy kit at `/admin/launch`

## Days 1–14 (parallel): email domain warm-up
- [ ] Buy a separate outreach domain (e.g. `tryvyomquant.in`), set SPF, DKIM, DMARC
- [ ] Use a warm-up service or send 5–10 real emails/day by hand for 2 weeks
- [ ] Keep `DAILY_SEND_CAP=20` in week 3, raise by ~10/week if bounce rate < 2%

## Day 3: product integration
- [ ] Frontend stores `ref` + `vq_click` (README snippet), sends them with signup
- [ ] Backend sends `signed_up`, `backtest_run`, `paper_deployed`, `live_deployed`, `subscribed`, `cancelled`
- [ ] Payment webhook sends `payment_succeeded` (net of GST) and `refunded`
- [ ] Test end to end with your own second email: click a creator link → sign up → pay ₹1 test plan → check `/admin/affiliates`
- [ ] "Refer a friend" page using `/referrals/code`; checkout uses `/referrals/discount`
- [ ] Footer link "Creators" → `https://growth.vyomquant.in/join`

## Day 4: supervised start
- [ ] Activate: 01 discovery, 02 outreach drafts, 05 content, 08 report, 12 launch reminders
- [ ] Do NOT activate 03 sender until the outreach domain is warm
- [ ] Read every draft carefully for the first week. Reject anything off-brand and note why
      (edit `growth_api/app/data/product_facts.json` or prompts in `llm.py` to fix the cause)

## Week 2
- [ ] Activate 04 lifecycle, 06/09 publishers, 07 replies, 11 creator nudges, 13 partners
- [ ] Recruit the first 10 creators by hand (DMs to creators you already watch) + the automated pipeline
- [ ] Wave 0 launch items: Startup India, Crunchbase, SaaSHub, AlternativeTo

## Week 3: launch week prep
- [ ] Activate 03 sender (warm domain)
- [ ] BetaList + Peerlist (wave 1)
- [ ] Line up creators and early users to try the product and leave honest comments on launch day
- [ ] Product Hunt assets: 1270×760 gallery, demo video, maker comment from the kit

## Week 4: launch
- [ ] Product Hunt (Tue–Thu, 12:01am Pacific), then Microlaunch, Uneed, Fazier
- [ ] Show HN the following week with the technical story
- [ ] Day 1 of next month: workflow 10 runs payouts → pay creators → mark paid with UTR

## Before the first rupee goes out
- [ ] Lawyer reviewed `growth_api/app/templates/creator_agreement_v1.md`
- [ ] CA confirmed TDS rate/threshold (`TDS_RATE`, `TDS_THRESHOLD_INR`) and GST treatment
- [ ] PAN collected from each creator before their first payout
- [ ] Website lists the exchanges you have actually tested (not only "110+")

## Weekly rhythm after launch (about 1.5 hours/week)
- Daily 10 min: `/approvals` and `/admin/manual`
- Monday: read the growth brief on Telegram, pick the 3 actions
- Monthly: pay creators from `/admin/payouts`; check `./backups` is being copied off-server
