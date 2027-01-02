"""Platform settings entered in the UI, applied to the running processes.

WHY THIS EXISTS. Every connector, the model client and the video pipeline read their
configuration from environment variables, and until now the only way to set one was to edit
the server's environment and redeploy. This module lets an owner set the same variables from
/admin/pipeline/setup.

HOW IT WORKS, AND WHY IT IS BUILT THIS WAY.

* **The same names, not a second configuration system.** A setting here *is* the environment
  variable of the same name. `apply()` writes the stored values into `os.environ`, so the 40-odd
  call sites that already read `os.getenv(...)` see a value set in the UI without being
  rewritten. What the UI sets takes precedence over the server environment; clearing it in the
  UI restores what the environment had.
* **Only catalogued names.** `CATALOGUE` is an allowlist. A row whose name is not in it is
  ignored, so the database cannot be used to change `GROWTH_DB_URL`, the session secret or the
  encryption key itself.
* **Secrets are encrypted.** A secret is stored as `crypto.encrypt(value)` and never rendered
  back: the page shows that it is set, its source and a fingerprint, not the value. With no
  `SOCIAL_SECRET_KEY` on the server, saving a secret is refused and says why. This is the one
  value that cannot come from the UI, because it is what protects the others.
* **Every process converges.** The web process re-reads the table at most every
  `REFRESH_SECONDS` (one indexed query) and the media worker does the same once a tick, so a
  value saved on the web host reaches the worker on another machine within a tick.
  Connectors are re-registered after a change, so turning a platform on needs no restart.

THE MEDIA WORKER HEARTBEAT lives here too, because it answers the setup question "can this
deployment make videos?": a worker writes its capabilities (FFmpeg, voice, fonts, Veo) every
minute, and the setup page reads them instead of guessing from the web host, which deliberately
has no FFmpeg.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field

from . import crypto
from .db import one, q

log = logging.getLogger(__name__)

#: How often a process re-checks the table for changes. One cheap query.
REFRESH_SECONDS = 20

#: A worker whose last heartbeat is older than this is reported offline.
WORKER_STALE_SECONDS = 180


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    label: str
    kind: str = "text"  # text | secret | flag | choice | number | json
    help: str = ""
    choices: tuple[str, ...] = ()
    placeholder: str = ""
    #: For flags: the value the code uses when nothing is stored. The Setup form shows it, so
    #: saving a section does not silently flip a default-on switch off.
    default: str = ""

    @property
    def secret(self) -> bool:
        return self.kind in ("secret", "json")


@dataclass(frozen=True, slots=True)
class Section:
    key: str
    title: str
    group: str  # foundation | video | platform
    purpose: str
    fields: tuple[Field, ...] = ()
    steps: tuple[str, ...] = ()
    #: The social provider whose readiness this section feeds, if any.
    provider: str = ""
    #: Platform that offers a "Connect account" OAuth button in social/oauth.py.
    oauth: str = ""
    #: What a destination is on this platform, for the "add destination" hint.
    destination: str = ""
    links: tuple[tuple[str, str], ...] = field(default_factory=tuple)


def _flag(name: str, label: str, help: str = "", *, on: bool = False) -> Field:
    return Field(name, label, "flag", help, default="true" if on else "")


#: Kept in step with llm.KNOWN_MODELS (not imported: settings loads before llm's client).
_GROK_MODELS = ("grok-4.7", "grok-4.6", "grok-4.5", "grok-4.3", "grok-4.20-0309-reasoning",
                "grok-4.20-0309-non-reasoning")


SECTIONS: tuple[Section, ...] = (
    # ------------------------------------------------------------------ foundation
    Section(
        "ai", "AI writing model (xAI Grok)", "foundation",
        "Writes every post, carousel and video script. Without it nothing is generated.",
        (Field("XAI_API_KEY", "xAI API key", "secret", "From console.x.ai → API keys."),
         *(f for task, label, model, effort in (
             ("TEXT", "Text posts", "grok-4.7", "low"),
             ("CAROUSEL", "Carousels", "grok-4.7", "low"),
             ("VIDEO", "Video research, scripts and storyboards", "grok-4.7", "medium"))
           for f in (
             Field(f"XAI_MODEL_{task}", f"{label}: model", "choice",
                   f"Default {model}. If xAI refuses a model, that call falls back to "
                   f"grok-4.20 non-reasoning.", choices=_GROK_MODELS),
             Field(f"XAI_EFFORT_{task}", f"{label}: reasoning budget", "choice",
                   f"Default {effort}. Higher thinks longer and costs more per call; none "
                   f"turns reasoning off.", choices=("none", "low", "medium", "high"))))),
        ("Create an API key at console.x.ai.", "Paste it here and save.",
         "Optional: pick a model and reasoning budget per format. The defaults use the newest "
         "Grok, thinking more for video than for posts and carousels."),
    ),
    Section(
        "public", "Public address", "foundation",
        "Instagram and Threads fetch media from this address, and OAuth callbacks return to it.",
        (Field("GROWTH_PUBLIC_URL", "Public URL of this app", "text",
               "e.g. https://growth.vyomquant.in — no trailing slash.",
               placeholder="https://growth.vyomquant.in"),),
    ),
    Section(
        "autopilot", "Automation switches", "foundation",
        "Scheduled plans draft content on a cadence. One-off runs from the Create step work "
        "even while this is off.",
        (_flag("AUTOPILOT_ENABLED", "Let scheduled plans fire"),
         Field("AUTOPILOT_MAX_PER_TICK", "Plans fired per scheduler tick", "number",
               "Cost guard. Default 3."),
         Field("AUTOPILOT_DEVTO_TAGS", "Default Dev.to tags", "text",
               "Comma-separated, up to four.", placeholder="trading,python,crypto,algotrading")),
    ),
    Section(
        "ai_company", "AI Company agents", "foundation",
        "Agents that take on company tasks. Everything outside Growth OS needs a person's approval, "
        "and no agent can move money, trade, deploy or change an account.",
        (_flag("AGENT_RUNTIME_ENABLED", "Accept agent tasks"),
         _flag("AGENT_EXECUTION_ENABLED", "Let agents run",
               "While this is off, tasks wait in the queue."),
         _flag("AGENT_SCHEDULES_ENABLED", "Start scheduled workflows and read the SaaS event feed"),
         Field("ANTHROPIC_API_KEY", "Anthropic API key", "secret",
               "From platform.claude.com, API keys. Claude Opus 5.6 needs an organisation with "
               "30-day data retention."),
         Field("AGENT_DAILY_BUDGET_USD", "Daily limit (US dollars)", "number", "Default 5."),
         Field("AGENT_MONTHLY_BUDGET_USD", "Monthly limit (US dollars)", "number", "Default 50."),
         Field("AGENT_MAX_CONCURRENCY", "Agents running at once", "number", "1-32. Default 4."),
         Field("SAAS_API_BASE_URL", "VyomQuant SaaS address", "text",
               "The https address of the product's API. Read-only."),
         Field("SAAS_API_READ_SECRET", "SaaS read secret", "secret",
               "The same value as GROWTH_API_READ_SECRET in the SaaS.")),
        ("Add the API key and save.", "Turn on accepting tasks, then create one in AI Company.",
         "Turn on running when you are happy with the limits."),
        links=(("AI Company", "/admin/company"), ("Configuration", "/admin/company/configuration")),
    ),
    Section(
        "crypto_news", "Crypto News Intelligence", "foundation",
        "Automated RSS/Atom discovery, deduplication, clustering, trending & VyomQuant relevance scoring.",
        (_flag("CRYPTO_NEWS_ENABLED", "Enable Crypto News ingestion & scoring", on=True),
         _flag("CRYPTO_NEWS_AUTOPILOT_ENABLED", "Allow autopilot to select approved trending crypto news"),
         _flag("CRYPTO_NEWS_REQUIRE_REVIEW", "Require editorial review/corroboration before publishing", on=True),
         _flag("CRYPTO_NEWS_AI_ENRICHMENT_ENABLED", "Enable optional AI enrichment (disabled by default)"),
         Field("CRYPTO_NEWS_INGEST_INTERVAL_SECONDS", "Ingestion interval (seconds)", "number",
               "Default 600 (10 minutes)."),
         Field("CRYPTO_NEWS_SCORING_INTERVAL_SECONDS", "Scoring interval (seconds)", "number",
               "Default 900 (15 minutes)."),
         Field("CRYPTO_NEWS_SNAPSHOT_INTERVAL_SECONDS", "Snapshot interval (seconds)", "number",
               "Default 1800 (30 minutes)."),
         Field("CRYPTO_NEWS_MIN_TREND_SCORE", "Minimum trend score for autopilot", "number",
               "0-100. Default 50."),
         Field("CRYPTO_NEWS_MIN_RELEVANCE_SCORE", "Minimum relevance score for autopilot", "number",
               "0-100. Default 60.")),
    ),
    Section(
        "postiz", "Postiz relay (one connection for every platform)", "foundation",
        "Posts to X, LinkedIn, Facebook, Instagram, Threads, YouTube, TikTok, Pinterest, Reddit, "
        "Bluesky, Mastodon and more through Postiz, which has already passed each platform's "
        "app review. Connect your accounts inside Postiz once; approved posts then publish "
        "automatically. A platform with its own keys below keeps using them.",
        (Field("POSTIZ_API_KEY", "Postiz API key", "secret",
               "Postiz → Settings → Public API → copy the key."),
         Field("POSTIZ_API_URL", "API URL", "text",
               "Leave empty for Postiz Cloud. For a self-hosted Postiz, its backend URL.",
               placeholder="https://api.postiz.com"),
         _flag("POSTIZ_ENABLED", "Use the Postiz relay (on by default once a key is saved)"),
         _flag("POSTIZ_ROUTE_ALL", "Send every approved post through Postiz (when Postiz has a "
                                   "channel for the platform), even where this app has the "
                                   "platform's own keys"),
         Field("POSTIZ_REDDIT_SUBREDDIT", "Default subreddit for Reddit posts", "text",
               "Used when a Reddit post names none. Without one, Reddit posts are held.",
               placeholder="algotrading"),
         Field("POSTIZ_PINTEREST_BOARD", "Pinterest board id", "text",
               "Board every pin goes to unless the post names another."),
         Field("POSTIZ_CONFIRM_SECONDS", "Seconds to wait for confirmation", "number",
               "Default 60. Unconfirmed posts are re-checked every 15 minutes, never re-sent."),
         Field("POSTIZ_SETTINGS_JSON", "Advanced: per-platform Postiz settings", "text",
               'e.g. {"youtube": {"type": "unlisted"}}')),
        ("Create an account at postiz.com (or self-host it) and add each social account with "
         "'Add channel'.",
         "Settings → Public API: copy the API key, paste it here, save.",
         "Press 'Import channels from Postiz' below: every channel becomes a ready destination."),
    ),
    # ------------------------------------------------------------------ video and audio
    Section(
        "video", "Video and voice", "video",
        "Narrated videos: script → voice-over (edge-tts, free) → b-roll → FFmpeg render → "
        "long cut + vertical Short + thumbnail. Rendering runs on the media worker.",
        (Field("PIXABAY_API_KEY", "Pixabay API key (stock footage)", "secret",
               "Free and instant at pixabay.com/api/docs. Without it, stock-footage scenes "
               "become motion graphics."),
         Field("VIDEO_VISUAL_SOURCE", "Footage source", "choice",
               "Classic engine only. mixed = your recordings first, Pixabay stock fills the rest.",
               ("mixed", "creative")),
         _flag("VIDEO_DISCLAIMER_IN_VIDEO", "Burn the risk disclaimer into every video",
               on=True),
         _flag("VIDEO_END_CARD", "End every video and Short on a QR code card", on=True),
         Field("VIDEO_QR_URL", "Where the QR code points", "text",
               "Default: the product site. Each video adds its own utm_campaign so visits "
               "from a video's code are counted per video.",
               placeholder="https://vyomquant.in/"),
         Field("VIDEO_END_CARD_HEADLINE", "End card headline", "text",
               "The ask above the QR code on every video's last card. Fixed rather than taken "
               "from the last scene, whose narration is often the spoken risk disclosure.",
               placeholder="Try it on VyomQuant"),
         Field("VIDEO_ENGINE", "Video engine", "choice",
               "storyboard = scene-by-scene motion graphics with word-level captions (edit any "
               "scene, only changed scenes re-render). classic = narration over b-roll.",
               ("storyboard", "classic")),
         Field("VIDEO_VOICE_PROVIDER", "Voice", "choice",
               "edge-tts is free. voxcpm is VoxCPM2 on your self-hosted GPU server (below), "
               "started only while a video is voiced; edge-tts is used if it is unreachable.",
               ("edge-tts", "voxcpm")),
         Field("VIDEO_TTS_VOICE", "edge-tts voice", "text",
               "e.g. en-US-GuyNeural, en-IN-PrabhatNeural, hi-IN-MadhurNeural.",
               placeholder="en-US-GuyNeural"),
         Field("VOXCPM_VOICE_PROMPT", "VoxCPM voice description", "text",
               "Used when the GPU server has no reference clip, e.g. 'A calm, confident "
               "Indian male narrator'.")),
        ("Get a free Pixabay key at pixabay.com/api/docs and paste it here (optional).",
         "Start the media worker (see the Video engine card above) — the web host has no FFmpeg "
         "by design."),
    ),
    Section(
        "gpu", "Self-hosted GPU: voice and AI footage (optional)", "video",
        "One GPU server you own runs VoxCPM2 (voice), Wan 2.2 (AI video footage) and "
        "FLUX.1-schnell (images), all open models with no per-use fees. It is stopped except "
        "while a video is being voiced or its AI scenes generated. Replaces paid Google Veo.",
        (_flag("GPU_MEDIA_AUTO_LAUNCH", "Launch a GPU only when needed (deletes itself after)"),
         Field("GPU_MEDIA_SECURITY_GROUP", "GPU security group id", "text",
               "Allows port 8808 from the media worker only.", placeholder="sg-..."),
         Field("GPU_MEDIA_SUBNET_IDS", "Subnets to try (comma-separated)", "text",
               "Spot capacity differs by zone, so list every subnet of the worker's VPC."),
         Field("GPU_MEDIA_FALLBACK_REGION", "Fallback region when this one has no GPU", "text",
               "Tried after the home region, e.g. us-east-1. Needs its own subnets, security "
               "group and cache bucket below (see infra/gpu-media/README.md).",
               placeholder="us-east-1"),
         Field("GPU_MEDIA_FALLBACK_SUBNET_IDS", "Fallback subnets (comma-separated)", "text"),
         Field("GPU_MEDIA_FALLBACK_SECURITY_GROUP", "Fallback security group id", "text"),
         Field("GPU_MEDIA_FALLBACK_BUCKET", "Fallback model-cache bucket", "text",
               "A copy of the gpu-media/ cache in the fallback region."),
         _flag("GPU_MEDIA_SPOT", "Use spot instances first (about 60% cheaper)", on=True),
         Field("GPU_MEDIA_IDLE_MINUTES", "Delete the GPU after this many idle minutes", "number",
               placeholder="3"),
         _flag("VIDEO_AI_FOOTAGE", "Let the storyboard use AI footage scenes (a few per video)",
               on=True),
         _flag("VIDEO_AI_MUSIC", "Generate background music with ACE-Step 1.5 (check its "
                                 "weights licence first)"),
         Field("HF_TOKEN", "Hugging Face token (optional, for FLUX keyframes)", "secret",
               "FLUX.1-schnell is gated: accept its terms at huggingface.co/black-forest-labs/"
               "FLUX.1-schnell, create a read token, paste it here. AI shots then start from a "
               "sharp FLUX keyframe; without it Wan makes them from text."),
         Field("GPU_MEDIA_URL", "Or: your own always-on GPU server URL", "text",
               "Leave empty to use launch-per-batch.", placeholder="http://10.0.1.20:8808"),
         Field("GPU_MEDIA_API_KEY", "Token for your own server", "secret",
               "Only for your own server; launched instances get a fresh token each time.")),
        ("Switch on 'Launch a GPU only when needed', fill the security group and subnets "
         "(see infra/gpu-media/README.md).",
         "Set Voice to voxcpm above to narrate with VoxCPM2; turn on AI footage and music.",
         "Nothing runs or bills until a video needs it; the instance deletes itself after."),
    ),
    Section(
        "carousel", "Carousel design", "video",
        "Designed 1080×1350 slides (cover, points, checklists, big numbers, charts, quotes, "
        "call to action) for Instagram, LinkedIn, Facebook and Threads carousels.",
        (Field("CAROUSEL_HANDLE", "Handle printed on slides", "text", placeholder="@vyomquant"),
         _flag("CAROUSEL_QR", "End every carousel on a slide with a QR code to the site",
               on=True),
         Field("CAROUSEL_THEME", "Default look", "choice",
               "Each plan can pick its own look on the Create page.",
               ("midnight", "aurora", "clean", "terminal", "sunset"))),
    ),
    # ------------------------------------------------------------------ platforms
    Section(
        "youtube", "YouTube (videos and Shorts)", "platform",
        "Uploads the long cut as a video and the vertical cut as a Short.",
        (_flag("YOUTUBE_ENABLED", "Publish to YouTube"),
         Field("YOUTUBE_CLIENT_ID", "OAuth client id", "text"),
         Field("YOUTUBE_CLIENT_SECRET", "OAuth client secret", "secret"),
         Field("YOUTUBE_PRIVACY", "Upload privacy", "choice",
               "Until Google audits your project, uploads are forced private.",
               ("public", "unlisted", "private"))),
        ("Google Cloud console → enable 'YouTube Data API v3'.",
         "OAuth consent screen → External; add yourself as a test user.",
         "Credentials → OAuth client id → Web application. Authorised redirect URI: "
         "{public}/admin/social/oauth/youtube/callback",
         "Paste the client id and secret here and switch YouTube on.",
         "Press 'Connect account' and approve with the channel's Google account.",
         "Add a destination for the channel (type: channel)."),
        provider="youtube", oauth="youtube", destination="the channel",
    ),
    Section(
        "instagram", "Instagram (carousels, Reels, images)", "platform",
        "Publishes through the Instagram Graph API of a Business or Creator account.",
        (_flag("INSTAGRAM_ENABLED", "Publish to Instagram"),
         Field("INSTAGRAM_USER_ID", "Instagram business account id", "text"),
         Field("INSTAGRAM_ACCESS_TOKEN", "Long-lived access token", "secret")),
        ("Convert the account to Business/Creator and link it to a Facebook Page.",
         "In a Meta developer app add Instagram Graph API; grant instagram_content_publish.",
         "Generate a long-lived token and copy the Instagram account id.",
         "Make sure the Public URL above is reachable: Instagram downloads media from it."),
        provider="instagram", destination="the Instagram account",
    ),
    Section(
        "facebook", "Facebook Page", "platform", "Posts text, images and videos to a Page.",
        (_flag("FACEBOOK_ENABLED", "Publish to Facebook"),
         Field("FB_PAGE_ID", "Page id", "text"),
         Field("FB_PAGE_TOKEN", "Page access token", "secret"),
         Field("FB_APP_ID", "App id", "text"),
         Field("FB_APP_SECRET", "App secret", "secret")),
        ("Meta developer app → add Pages API; grant pages_manage_posts.",
         "Generate a long-lived Page token for the Page."),
        provider="facebook", destination="the Page",
    ),
    Section(
        "threads", "Threads", "platform", "Text, image and video posts.",
        (_flag("THREADS_ENABLED", "Publish to Threads"),
         Field("THREADS_USER_ID", "Threads user id", "text"),
         Field("THREADS_ACCESS_TOKEN", "Long-lived access token", "secret")),
        ("Meta developer app → add the Threads API; grant threads_content_publish.",
         "Generate a long-lived token for the Threads profile."),
        provider="threads", destination="the profile",
    ),
    Section(
        "linkedin", "LinkedIn", "platform", "Text posts to a member profile or company page.",
        (_flag("LINKEDIN_ENABLED", "Publish to LinkedIn"),
         Field("LINKEDIN_ACCESS_TOKEN", "Access token", "secret", "Scope w_member_social or "
               "w_organization_social."),
         Field("LINKEDIN_AUTHOR_URN", "Author URN", "text",
               placeholder="urn:li:organization:12345")),
        ("LinkedIn developer portal → create an app → request 'Share on LinkedIn' "
         "(or Community Management API for a company page).",
         "Generate an access token and paste it with the author URN."),
        provider="linkedin", destination="the profile or page",
    ),
    Section(
        "x", "X (posts, threads and Communities)", "platform",
        "Posts and threads, optionally into an X Community. X bills per post.",
        (Field("X_PUBLISH_ENABLED", "Publish to X", "flag"),
         Field("X_CLIENT_ID", "OAuth 2.0 client id", "text"),
         Field("X_CLIENT_SECRET", "OAuth 2.0 client secret", "secret"),
         Field("X_USD_PER_POST", "Price per post, USD", "number",
               "From your X API plan; required so spend is reported."),
         Field("X_COMMUNITY_ID", "Default Community id (optional)", "text",
               "Per-destination Community ids override this.")),
        ("developer.x.com → project → app → User authentication: OAuth 2.0, type Web App, "
         "permissions Read and write.",
         "Callback URI: {public}/admin/social/oauth/x/callback",
         "Paste client id, secret and your per-post price, switch X on.",
         "Press 'Connect account' and approve as the posting account.",
         "Add a destination: the profile, or a Community (type: group, id = Community id)."),
        provider="x", oauth="x", destination="the profile or Community",
    ),
    Section(
        "telegram", "Telegram", "platform", "Posts to channels and groups through a bot.",
        (Field("TELEGRAM_PUBLISH_ENABLED", "Publish to Telegram", "flag"),
         Field("TELEGRAM_BOT_TOKEN", "Bot token", "secret", "From @BotFather.")),
        ("Create a bot with @BotFather and copy its token.",
         "Add the bot to your channel as an administrator allowed to post.",
         "Add a destination with the channel's @username or numeric id."),
        provider="telegram", destination="the channel (@name or -100… id)",
    ),
    Section(
        "discord", "Discord", "platform",
        "Posts to channels through an incoming webhook per channel (simplest) or a bot.",
        (_flag("DISCORD_ENABLED", "Publish to Discord"),
         Field("DISCORD_BOT_TOKEN", "Bot token (only for bot mode)", "secret")),
        ("Channel settings → Integrations → Webhooks → New webhook → copy URL.",
         "Add a destination in webhook mode and paste the URL there (it is stored encrypted)."),
        provider="discord", destination="the channel webhook",
    ),
    Section(
        "reddit", "Reddit", "platform",
        "API posting needs Reddit's commercial approval; until then posts are prepared for "
        "manual submission.",
        (Field("REDDIT_PUBLISH_ENABLED", "Publish through the API", "flag"),
         Field("REDDIT_CLIENT_ID", "App client id", "text"),
         Field("REDDIT_CLIENT_SECRET", "App secret", "secret"),
         Field("REDDIT_COMMERCIAL_APPROVAL_STATUS", "Commercial approval", "choice",
               "Set to approved only once Reddit has granted it.",
               ("none", "pending", "approved"))),
        ("reddit.com/prefs/apps → create a 'web app'. Redirect URI: "
         "{public}/admin/social/oauth/reddit/callback",
         "Paste id and secret, press 'Connect account'.",
         "Add each subreddit as a destination and record its rules."),
        provider="reddit", oauth="reddit", destination="each subreddit",
    ),
    Section(
        "bluesky", "Bluesky", "platform", "Text and image posts.",
        (_flag("BLUESKY_ENABLED", "Publish to Bluesky"),
         Field("BLUESKY_HANDLE", "Handle", "text", placeholder="vyomquant.bsky.social"),
         Field("BLUESKY_APP_PASSWORD", "App password", "secret",
               "Settings → Privacy and security → App passwords.")),
        provider="bluesky", destination="the profile",
    ),
    Section(
        "mastodon", "Mastodon", "platform", "Text and image posts.",
        (_flag("MASTODON_ENABLED", "Publish to Mastodon"),
         Field("MASTODON_INSTANCE", "Instance URL", "text", placeholder="https://mastodon.social"),
         Field("MASTODON_ACCESS_TOKEN", "Access token", "secret",
               "Preferences → Development → New application (write:statuses, write:media).")),
        provider="mastodon", destination="the profile",
    ),
    Section(
        "devto", "Dev.to", "platform", "Long-form articles.",
        (_flag("DEVTO_ENABLED", "Publish to Dev.to"),
         Field("DEVTO_API_KEY", "API key", "secret", "dev.to → Settings → Extensions.")),
        provider="devto", destination="the account",
    ),
    Section(
        "blog", "VyomQuant blog", "platform",
        "Articles on www.vyomquant.in. No key: the website collects approved articles itself.",
        (_flag("BLOG_ENABLED", "Publish to the website blog",
               "Turning it off empties the feed at once."),
         _flag("BLOG_WEB_RESEARCH", "Search the web before writing",
               "Finds sources and opens each page to check it. xAI bills every search, on top of the "
               "writing. Off: articles come from the model's own knowledge and list no sources."),
         Field("GSC_SERVICE_ACCOUNT_JSON", "Google Search Console key", "json",
               "Optional. The JSON key of a Google service account. With it the Blog page shows how "
               "each article does in Google and what to improve. It can only read."),
         Field("GSC_PROPERTY", "Search Console property", "text",
               "As Search Console shows it. Leave empty for sc-domain:vyomquant.in.",
               placeholder="sc-domain:vyomquant.in")),
        ("Turn it on, then add a destination with the place www.vyomquant.in.",
         "In the website repository, set the GitHub Actions variable BLOG_FEED_URL to "
         "{public}/public/blog-feed.json. docs/website-blog.md has the rest.",
         "For Google results: in Google Cloud, enable the Search Console API and create a service "
         "account with a JSON key. In Search Console, open Settings, Users and permissions, and add "
         "the account's email address as a restricted user."),
        provider="blog", destination="the website",
    ),
    Section(
        "tiktok", "TikTok", "platform",
        "Video and photo posts through TikTok's own Content Posting API. Free. Posts are private "
        "until TikTok audits your app; then set privacy to public.",
        (_flag("TIKTOK_ENABLED", "Publish to TikTok"),
         Field("TIKTOK_CLIENT_KEY", "Client key", "text"),
         Field("TIKTOK_CLIENT_SECRET", "Client secret", "secret"),
         Field("TIKTOK_PRIVACY", "Who sees posts", "choice",
               "SELF_ONLY until the audit is approved, then PUBLIC_TO_EVERYONE.",
               ("SELF_ONLY", "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS",
                "FOLLOWER_OF_CREATOR"))),
        ("developers.tiktok.com → Manage apps → Connect an app. Add the products 'Login Kit' and "
         "'Content Posting API' (turn on Direct Post).",
         "Scopes: user.info.basic, video.publish, video.upload. Redirect URI: "
         "{public}/admin/social/oauth/tiktok/callback",
         "URL properties → verify the domain of {public} (needed for photo posts).",
         "Terms of service URL {public}/legal/terms, privacy policy URL {public}/legal/privacy.",
         "Paste the client key and secret here, switch TikTok on, press 'Connect account'.",
         "Submit the app for audit (free). When approved, set 'Who sees posts' to public."),
        provider="tiktok", oauth="tiktok", destination="the connected TikTok account",
        links=(("TikTok for Developers", "https://developers.tiktok.com/apps"),),
    ),
    Section(
        "pinterest", "Pinterest", "platform",
        "Image and video pins to your boards through Pinterest's own API. Free.",
        (_flag("PINTEREST_ENABLED", "Publish to Pinterest"),
         Field("PINTEREST_CLIENT_ID", "App id", "text"),
         Field("PINTEREST_CLIENT_SECRET", "App secret key", "secret"),
         Field("PINTEREST_LINK", "Link every pin to", "text",
               "Optional. UTM tags are added automatically.",
               placeholder="https://vyomquant.in"),
         Field("PINTEREST_API_BASE", "API base", "text",
               "Leave empty. Use https://api-sandbox.pinterest.com while on Trial access.")),
        ("developers.pinterest.com → My apps → Connect app (needs a Pinterest business account).",
         "Redirect URI: {public}/admin/social/oauth/pinterest/callback",
         "Privacy policy URL: {public}/legal/privacy",
         "Paste the app id and secret here, switch Pinterest on, press 'Connect account'.",
         "Add each board as a destination by its name. Request Standard access (free) for "
         "unlimited public pins."),
        provider="pinterest", oauth="pinterest", destination="each board, by name",
        links=(("Pinterest developers", "https://developers.pinterest.com/apps/"),),
    ),
    Section(
        "whatsapp", "WhatsApp Channel", "platform",
        "WhatsApp has no API for posting to a Channel. Posts are generated and approved here, "
        "then you paste them from the manual queue (one click copies text and media).",
        provider="whatsapp", destination="the channel invite link",
    ),
    Section(
        "tradingview", "TradingView Ideas", "platform",
        "TradingView has no publishing API. Ideas are generated and approved here and posted "
        "from the manual queue with a chart attached.",
        provider="tradingview", destination="your TradingView profile",
    ),
)

CATALOGUE: dict[str, Field] = {f.name: f for s in SECTIONS for f in s.fields}
SECTION_BY_KEY: dict[str, Section] = {s.key: s for s in SECTIONS}

#: Settings whose value is turned into something else on apply.
_SERVICE_ACCOUNT = "GOOGLE_SERVICE_ACCOUNT_JSON"
_CREDENTIALS_FILE_ENV = "GOOGLE_APPLICATION_CREDENTIALS"

_lock = threading.Lock()
#: What the environment had before this module overrode a name. `None` = it was unset.
_baseline: dict[str, str | None] = {}
_signature: tuple | None = None
_checked_at = 0.0


# --------------------------------------------------------------------------- store

class SettingError(ValueError):
    """A value was refused. The message says why and never contains the value."""


def normalise(fld: Field, raw: str) -> str:
    value = (raw or "").strip()
    if fld.kind == "flag":
        return "true" if value.lower() in ("1", "true", "yes", "on") else "false"
    if not value:
        return ""
    if fld.kind == "choice" and value not in fld.choices:
        raise SettingError(f"{fld.label}: choose one of {', '.join(fld.choices)}.")
    if fld.kind == "number":
        try:
            float(value)
        except ValueError:
            raise SettingError(f"{fld.label} must be a number.") from None
    if fld.kind == "json":
        try:
            parsed = json.loads(value)
        except ValueError:
            raise SettingError(f"{fld.label} is not valid JSON.") from None
        if not isinstance(parsed, dict) or parsed.get("type") != "service_account":
            raise SettingError(f"{fld.label} must be a Google service-account key file.")
        value = json.dumps(parsed, separators=(",", ":"))
    if fld.name in ("GROWTH_PUBLIC_URL", "MASTODON_INSTANCE"):
        if not value.startswith("https://"):
            raise SettingError(f"{fld.label} must start with https://.")
        value = value.rstrip("/")
    if fld.name.endswith("_URL") and not value.startswith(("http://", "https://")):
        # Browsers autofill a saved login into a text box that sits above a password box;
        # an e-mail address in GPU_MEDIA_URL once sent every GPU request nowhere.
        raise SettingError(f"{fld.label} must start with http:// or https://.")
    if fld.name.startswith("CAROUSEL_") and fld.name != "CAROUSEL_HANDLE":
        if not (value.startswith("#") and len(value) in (4, 7)):
            raise SettingError(f"{fld.label} must be a hex colour like #4F8CFF.")
    if "\n" in value and fld.kind != "json":
        raise SettingError(f"{fld.label} must be a single line.")
    return value


def save(name: str, raw: str, *, user_id: int | None) -> str:
    """Store one setting. Returns 'saved', 'cleared' or 'unchanged'. Raises SettingError."""
    fld = CATALOGUE.get(name)
    if fld is None:
        raise SettingError("That setting cannot be changed here.")
    value = normalise(fld, raw)
    if not value:
        if fld.secret:  # an empty secret box means "keep what is stored"
            return "unchanged"
        q("DELETE FROM app_settings WHERE name = %s", (name,))
        return "cleared"
    stored = value
    if fld.secret:
        if not crypto.available():
            raise SettingError(
                f"{fld.label} was not saved: secrets are stored encrypted and this server has "
                f"no encryption key. Set SOCIAL_SECRET_KEY in the server environment once "
                f"(see the Foundation card); after that every key can be entered here.")
        stored = crypto.encrypt(value)
    q("""INSERT INTO app_settings (name, value, secret, updated_by, updated_at)
         VALUES (%s,%s,%s,%s,now())
         ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, secret = EXCLUDED.secret,
                                          updated_by = EXCLUDED.updated_by, updated_at = now()""",
      (name, stored, fld.secret, user_id))
    return "saved"


def clear(name: str) -> None:
    if name not in CATALOGUE:
        raise SettingError("That setting cannot be changed here.")
    q("DELETE FROM app_settings WHERE name = %s", (name,))


def stored_rows() -> dict[str, dict]:
    return {r["name"]: r for r in q("SELECT * FROM app_settings")}


def status(name: str, rows: dict[str, dict] | None = None) -> dict:
    """How a setting is currently provided. Never returns a secret value."""
    fld = CATALOGUE[name]
    rows = stored_rows() if rows is None else rows
    row = rows.get(name)
    # The server environment's own value: what was there before this module overrode it.
    env_value = _baseline[name] if name in _baseline else os.environ.get(name)
    if row is not None:
        source = "set here"
    elif env_value:
        source = "server environment"
    else:
        source = "not set"
    shown = ""
    if not fld.secret:
        shown = row["value"] if row is not None else (env_value or "")
    return {"source": source, "value": shown,
            "fingerprint": crypto.fingerprint(row["value"]) if (row and fld.secret) else "",
            "updated_at": row["updated_at"] if row else None,
            "is_set": source != "not set"}


# --------------------------------------------------------------------------- apply

def _write_service_account(value: str) -> str:
    digest = hashlib.sha256(value.encode()).hexdigest()[:12]
    path = os.path.join(tempfile.gettempdir(), f"vq-gcp-{digest}.json")
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(value)
    return path


def _set(name: str, value: str) -> None:
    if name not in _baseline:
        _baseline[name] = os.environ.get(name)
    os.environ[name] = value


def _restore(name: str) -> None:
    original = _baseline.pop(name, None)
    if original is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = original


def apply() -> list[str]:
    """Write every stored setting into this process's environment. Returns the names applied."""
    applied: set[str] = set()
    with _lock:
        for row in q("SELECT name, value, secret FROM app_settings"):
            name = row["name"]
            if name not in CATALOGUE:
                continue
            value = row["value"]
            if row["secret"]:
                try:
                    value = crypto.decrypt(value)
                except crypto.CryptoUnavailable as exc:
                    log.warning("setting %s could not be decrypted: %s", name, exc)
                    continue
            if name == _SERVICE_ACCOUNT:
                _set(_CREDENTIALS_FILE_ENV, _write_service_account(value))
                applied.add(_CREDENTIALS_FILE_ENV)
            _set(name, value)
            applied.add(name)
        for name in list(_baseline):
            if name not in applied:
                _restore(name)
    return sorted(applied)


def _reregister() -> None:
    try:
        from . import connectors, social
        connectors.register()
        social.register()
    except Exception:  # noqa: BLE001 - a registry problem must not break the request
        log.exception("settings: re-registering connectors failed")


def refresh(force: bool = False) -> bool:
    """Re-apply settings if the table changed. Cheap; safe to call on every request/tick."""
    global _signature, _checked_at
    now = time.monotonic()
    if not force and now - _checked_at < REFRESH_SECONDS:
        return False
    _checked_at = now
    try:
        row = one("SELECT count(*) AS n, max(updated_at) AS m, "
                  "coalesce(string_agg(name, ',' ORDER BY name), '') AS names FROM app_settings")
    except Exception:  # noqa: BLE001 - table missing before migrate, or a DB blip
        return False
    signature = (row["n"], str(row["m"]), row["names"])
    if not force and signature == _signature:
        return False
    _signature = signature
    apply()
    _reregister()
    return True


# --------------------------------------------------------------------------- worker heartbeat

def beat(worker_id: str, kinds: str, capabilities: dict) -> None:
    q("""INSERT INTO worker_heartbeats (worker_id, kinds, capabilities, started_at, seen_at)
         VALUES (%s,%s,%s,now(),now())
         ON CONFLICT (worker_id) DO UPDATE SET kinds = EXCLUDED.kinds,
           capabilities = EXCLUDED.capabilities, seen_at = now()""",
      (worker_id, kinds, json.dumps(capabilities)))


def live_workers() -> list[dict]:
    try:
        return q("""SELECT *, extract(epoch FROM now() - seen_at) AS age
                      FROM worker_heartbeats
                     WHERE seen_at > now() - make_interval(secs => %s)
                  ORDER BY seen_at DESC""", (WORKER_STALE_SECONDS,))
    except Exception:  # noqa: BLE001
        return []


def worker_capabilities() -> dict:
    from . import carousel, video
    caps = {k: [ok, why] for k, (ok, why) in video.capabilities().items()}
    c_ok, c_why = carousel.available()
    caps["carousel"] = [c_ok, c_why]
    return caps


def host_can_render() -> bool:
    return bool(shutil.which("ffmpeg"))


def defer_heavy_to_worker() -> bool:
    """True when this host cannot render but a live worker can, so heavy jobs should wait for it.

    Used by `jobs._exclusions` when JOB_EXCLUDE_KINDS is unset: deploying a worker then routes
    rendering to it with no environment change on the web host.
    """
    if host_can_render():
        return False
    return bool(live_workers())


def video_engine() -> dict:
    """What the deployment can do for video, merged from live workers or this host."""
    workers = live_workers()
    if workers:
        caps = workers[0]["capabilities"] or {}
        return {"where": "worker", "workers": workers, "caps": caps,
                "can_render": bool((caps.get("ffmpeg") or [False])[0])}
    if host_can_render():
        caps = worker_capabilities()
        return {"where": "this host", "workers": [], "caps": caps, "can_render": True}
    return {"where": "none", "workers": [], "caps": {}, "can_render": False}
