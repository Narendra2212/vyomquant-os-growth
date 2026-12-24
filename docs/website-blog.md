# Publishing articles to the VyomQuant website

Growth OS writes the article, a person or an owner's plan approves it, and the website collects it.

```
idea or news story -> draft -> edit and revise -> slides -> approval
  -> /public/blog-feed.json -> website checks, builds, tests -> page
```

Growth OS holds no credential for the website. The feed is public and contains only articles that
were approved and published here and are not on the website yet. The website treats it as untrusted
text: it refuses HTML, images, scripts, and links in the text to anything but its own public pages.

## The Blog page

**Content pipeline -> Create -> Blog** (`/admin/pipeline/blog`) is where articles are made:

| Section | What it is for |
|---|---|
| Articles | Every article with its editor's score, what is left to fix, and whether its page is live |
| Write an article | A kind of article, the question it answers, and points to include |
| Write from the news | Stories from Crypto News that qualify, one button each |
| Ideas | Suggested subjects. Write one now, or leave them for a schedule |
| What you can post | The kinds of article, and what is never published |

An article's own page shows it as readers will see it, with the editor's review, the points that stop
approval, a text editor, *Ask for a new version*, and *Approve and publish*.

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

## How quality is kept

`blogwriter.write` drafts the article, has it reviewed by the model acting as a strict editor, makes
the changes, reviews it again and keeps the better version. Slides are written from the finished text
and may not add a figure to it. A script also looks for filler, long paragraphs and sentences, empty
headings and a missing link.

The editor is the same model that wrote the article, so its score is a filter and not proof. A score
below 8, any finding of the script, or an edit after the review keeps an article from being approved
automatically. None of it stops a person from approving.

## News

- A story qualifies when it is verified or corroborated, two independent publishers reported it, and
  the latest report is under three days old. This is checked again at approval and at publishing.
- The writer gets only the reports. The page names any figure that is in none of them, a text that
  does not name its publishers, and sentences copied from a report.
- Sources come from the news database, never from the model, and are linked under the article.
- **A person always approves news.** No plan can do it, whatever its settings.
- One story makes one article.

## Set-up

1. **Setup -> VyomQuant blog**: turn on *Publish to the website blog* (`BLOG_ENABLED`).
2. Open the Blog page and press **Connect the website**.
3. In the website repository, set the GitHub Actions variable `BLOG_FEED_URL` to
   `https://<this server>/public/blog-feed.json`. Until it is set, the website collects nothing.
   `docs/seo/BLOG-PUBLISHING.md` there covers the one-time steps for the first article.
4. Create an autopilot plan (text format) whose only destination is the blog, one or two posts a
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
tests, usually within two hours. Reviewers are notified when it is there, and once if it is still
missing after 12 hours; the website's *Publish article* workflow then says why.

## What the generator does

- Uses each of the plan's topics once, in order, then the ideas list, then proposes subjects no
  article has covered.
- Rewrites an article once when the checks refuse it, with the reasons. If problems remain it is
  filed for a person to fix.
- May state only the product facts in `growth_api/app/data/product_facts.json`.

## Stopping and correcting

- **Stop everything:** turn `BLOG_ENABLED` off. The feed is empty at once.
- **Change or remove a page that is live:** edit its file in the website repository. Set
  `draft: true` to withdraw it, and keep the file, so the address is not taken again.

The rules live in `growth_api/app/blog.py`, `blogslides.py` and `blognews.py`, and mirror the website's
`algo22-terminal/scripts/lib/importArticle.mjs` and `src/lib/blog/schema.js`, which decide. Change both together.
