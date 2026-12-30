# Publishing articles to the VyomQuant website

Growth OS writes the article, a person or an owner's plan approves it, and the website collects it.

```
idea or news story -> research -> plan -> sections -> edit and revise -> pictures and slides
  -> approval -> /public/blog-feed.json -> website checks, builds, tests -> page
  -> Google Search Console -> advice -> new version -> approval -> ...
```

Growth OS holds no credential for the website. The feed is public and contains only articles that
were approved and published here and are not on the website yet. The website treats it as untrusted
text: it refuses HTML, linked images, scripts, and links in the text to anything but its own public
pages.

## Approving hands the article over

Approving a blog article sends it to the website, on the Blog page (*Approve and publish*) and on the
Review page alike. "Published" here means it is on the feed. The website collects one article per
run of its *16 Publish Article* workflow (scheduled hourly at :41, but GitHub often runs it only every
few hours), checks it, builds and tests the site, and deploys; the page appears after that, and
the Blog page shows *The page is on the website* once Growth OS has seen it there.

## The Blog page

**Content pipeline -> Create -> Blog** (`/admin/pipeline/blog`) is where articles are made:

| Section | What it is for |
|---|---|
| Articles | Every article with its editor's score, what is left to fix, and whether its page is live |
| Results in Google | Visits, times shown and position of each live article, and what to improve |
| Write an article | A kind of article, the question it answers, and points to include |
| Write from the news | Stories from Crypto News that qualify, one button each |
| Ideas | Suggested subjects. Write one now, or leave them for a schedule |
| Rules for the writer | What reviewers want in every article |
| What you can post | The kinds of article, and what is never published |

An article's own page shows it as readers will see it, with its results in Google, the editor's review,
a search checklist, the research behind it, the points that stop approval, a text editor, *Ask for a new version*, and *Approve and publish*.

## An article: slides and text

Slides give the main points above the full text. They are text, not pictures: the website draws them
as cards to swipe, so search engines and screen readers read them. An article has three to eight, or
none. The editor takes them as plain text:

```
# Every trade has a price
= 0.2%
Paid on the way in and again on the way out.

# Two tests
[Without costs]
- Looks good
[With costs]
- Shows the truth
```

## Research

`blogresearch` finds the main search phrase, related phrases, the questions people ask, and what other
articles miss. Searches from Search Console go in when there are any.

With `BLOG_WEB_RESEARCH` on, the model also searches the web and proposes facts with a sentence quoted
from a page. Growth OS opens each page itself and keeps a fact only when that sentence is on it and
every number in the fact is in the sentence. An article that names such a publisher lists it under
*Sources*. xAI bills each search on top of the text. With it off, the article comes from the model's
general knowledge and lists no sources, so read its claims with more care.

## Long articles

A guide is planned first, then written section by section (`bloglong`), which gives about 1,800 to
2,800 words with an example, a table, internal links and a *Common questions* section. News is written
in one pass from its reports. An article may have 400 to 3,900 words.

## Pictures

The model describes a picture as data and code draws it: bars, a line, a flow or a decision path. A
number that is not in the article is refused. A chart that rests on no checked source is labelled
"Example figures". The website adds a cover and a card for link previews to every article. In the
editor a picture looks like this, and `[[figure:costs]]` marks its place in the text:

```
# What costs take
id: costs
kind: bars
unit: $
alt: Bars for two fee tiers, 40 and 100 dollars
caption: More trades, more cost.
- Maker = 40
- Taker = 100
```

`growth_api/app/data/figures.js` is a copy of the website's `src/lib/blog/figures.js`.

## How quality is kept

`blogwriter.write` drafts the article, has it reviewed by the model acting as a strict editor, makes
the changes, reviews it again and keeps the better version. Slides are written from the finished text
and may not add a figure to it. A script also looks for filler, long paragraphs and sentences, empty
headings and a missing link.

The editor is the same model that wrote the article, so its score is a filter and not proof. A score
below 8, any finding of the script, or an edit after the review keeps an article from being approved
automatically. None of it stops a person from approving.

The search checklist (`blogseo`) covers what a search engine needs to place a page: the phrase in the
title, opening and headings, lengths, internal links, common questions, pictures. It also covers what answer engines (Google's AI Overviews, ChatGPT, Perplexity) quote: an opening
paragraph of 40 to 80 words before the first heading that answers on its own, at least one heading
phrased as a reader's question, and, for news, a title in our own words rather than a report's
headline. It makes an article
eligible to rank. It does not make it rank, and nothing here can promise a position.

## Feedback

- **From Google.** Once a day `searchconsole` reads clicks, impressions, position and searches. From
  them `blogadvice` gives each live article at most one piece of advice: too early to judge, not
  shown, losing readers, seen but not opened, or close to the first page. Reviewers are notified.
- **New versions.** *Improve the article* or *Improve the title* writes the next version from the
  searches people used. It waits for approval like any article, and the live page stays as it is until
  the website replaces it at the same address. News is not updated.
- **From reviewers.** *Rules for the writer* go to the writer and the editor with every article. Tick
  *Keep to this in every future article* when asking for a new version to add one.

## News

- A story qualifies when it is verified or corroborated, two independent publishers reported it, and
  the latest report is under three days old. This is checked again at approval and at publishing.
- The writer gets only the reports. The page names any figure that is in none of them, a text that
  does not name its publishers, and sentences copied from a report.
- Sources come from the news database, never from the model, and are linked under the article.
- **A person always approves news.** No plan can do it, whatever its settings.
  The article's page shows the approval deadline: three days after the latest report. After it, the
  article can no longer be published.
- One story makes one article.

## Set-up

1. **Setup -> VyomQuant blog**: turn on *Publish to the website blog* (`BLOG_ENABLED`).
2. Open the Blog page and press **Connect the website**.
3. In the website repository, set the GitHub Actions variable `BLOG_FEED_URL` to
   `https://<this server>/public/blog-feed.json`. Until it is set, the website collects nothing.
   `docs/seo/BLOG-PUBLISHING.md` there covers the one-time steps for the first article.
4. Optional, for results from Google: in Google Cloud, enable the Search Console API and create a
   service account with a JSON key. In Search Console, open **Settings -> Users and permissions** and
   add the account's email address as a restricted user. Paste the key into *Google Search Console
   key* on the Setup page. It can only read.
5. Optional: turn on *Search the web before writing* (`BLOG_WEB_RESEARCH`).
6. Create an autopilot plan (text format) whose only destination is the blog, one or two posts a
   week, with auto-approve **off**. `AUTOPILOT_ENABLED` must be true for plans to run. With *Take a
   news story first* on, the plan writes from a story that qualifies before it takes a subject.

Read and approve the first five articles yourself. When they needed no correction, the owner can
turn on auto-approve for the plan.

## Approving

The Blog page and the review page show every public word: slides, sources, title, search description, excerpt, category, tags, web
address and body. An article with a problem cannot be approved, by hand or automatically, and the
page lists what to fix. Read for the things no script can check: is it correct, does it answer the
question in the title, does the code run?

**Approve and publish** on the Blog page does both. After approving on the review page, press
**Publish now** or schedule it. If *auto-publish* is on in the publishing
policy, approval alone is enough. Plans with auto-approve schedule the article themselves.

"Published" here means handed to the website. The page follows after the website's own build and
tests. Reviewers are notified when it is there, and once if it is still
missing after 12 hours; the website's *Publish article* workflow then says why.

## What the generator does

- Uses each of the plan's topics once, in order, then the ideas list, then proposes subjects no
  article has covered.
- Rewrites an article once when the checks refuse it, with the reasons. If problems remain it is
  filed for a person to fix.
- May state only the product facts in `growth_api/app/data/product_facts.json`.

## Stopping and correcting

- **Stop everything:** turn `BLOG_ENABLED` off. The feed is empty at once.
- **Change a page that is live:** use *Improve the article* here.
- **Remove a page that is live:** set `draft: true` in its file in the website repository. Keep the
  file, so the address is not taken again.

The rules live in `growth_api/app/blog.py`, `blogslides.py`, `blogfigures.py` and
`blognews.py`, and mirror the website's
`algo22-terminal/scripts/lib/importArticle.mjs` and `src/lib/blog/schema.js`, which decide. Change both together.
