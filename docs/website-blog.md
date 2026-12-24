# Publishing articles to the VyomQuant website

Growth OS writes the article, a person or an owner's plan approves it, and the website collects it.

```
topic -> draft -> checks -> approval -> /public/blog-feed.json -> website checks, builds, tests -> page
```

Growth OS holds no credential for the website. The feed is public and contains only articles that
were approved and published here and are not on the website yet. The website treats it as untrusted
text: it refuses HTML, images, scripts, and links to anything but its own public pages.

## Set-up

1. **Setup -> VyomQuant blog**: turn on *Publish to the website blog* (`BLOG_ENABLED`).
2. Add a destination on the blog platform with the place `www.vyomquant.in`, and confirm posting.
3. In the website repository, set the GitHub Actions variable `BLOG_FEED_URL` to
   `https://<this server>/public/blog-feed.json`. Until it is set, the website collects nothing.
   `docs/seo/BLOG-PUBLISHING.md` there covers the one-time steps for the first article.
4. Create an autopilot plan (text format) whose only destination is the blog, one or two posts a
   week, with auto-approve **off**. `AUTOPILOT_ENABLED` must be true for plans to run.

Read and approve the first five articles yourself. When they needed no correction, the owner can
turn on auto-approve for the plan.

## Approving

The review page shows every public word: title, search description, excerpt, category, tags, web
address and body. An article with a problem cannot be approved, by hand or automatically, and the
page lists what to fix. Read for the things no script can check: is it correct, does it answer the
question in the title, does the code run?

After approving, press **Publish now** or schedule it. If *auto-publish* is on in the publishing
policy, approval alone is enough. Plans with auto-approve schedule the article themselves.

"Published" here means handed to the website. The page follows after the website's own build and
tests, usually within two hours. Reviewers are notified when it is there, and once if it is still
missing after 12 hours; the website's *Publish article* workflow then says why.

## What the generator does

- Uses each of the plan's topics once, in order, then proposes subjects no article has covered.
- Rewrites an article once when the checks refuse it, with the reasons. If problems remain it is
  filed for a person to fix.
- Never writes articles from crypto news. A news story needs a link to its source, and articles
  link only to VyomQuant pages.
- May state only the product facts in `growth_api/app/data/product_facts.json`.

## Stopping and correcting

- **Stop everything:** turn `BLOG_ENABLED` off. The feed is empty at once.
- **Change or remove a page that is live:** edit its file in the website repository. Set
  `draft: true` to withdraw it, and keep the file, so the address is not taken again.

The rules live in `growth_api/app/blog.py` and mirror the website's
`algo22-terminal/scripts/lib/importArticle.mjs`, which decides. Change both together.
