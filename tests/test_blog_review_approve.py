"""Approving a blog article on the Review page hands it to the website, as the Blog page does.

Before this, the Review page only approved it: the article waited at "approved" for ever and the
website, which collects published articles only, never saw it.
"""
from growth_api.app import blog, jobs, publishing  # noqa: F401
from growth_api.app.db import one, q
from tests.test_all_formats import client_for
from tests.test_blog import dest, file, on, owner  # noqa: F401
from tests.test_social_meta import clean, make_destination, manager, migrated, user  # noqa: F401


def _run_publish_jobs():
    for job in q("SELECT * FROM jobs WHERE kind = 'publish_target' AND status = 'queued' ORDER BY id"):
        publishing.publish_target(job["payload"]["target_id"])


def test_review_page_approval_puts_the_article_on_the_feed(owner, dest):
    item, target = file(owner, dest)
    response = client_for(owner).post(f"/admin/review/{item['id']}/approve", follow_redirects=False)
    assert response.status_code == 303
    assert "website+blog+collects" in response.headers["location"]
    queued = one("SELECT * FROM jobs WHERE kind = 'publish_target' AND idempotency_key = %s",
                 (f"publish:{target['id']}",))
    assert queued is not None
    _run_publish_jobs()
    assert one("SELECT status FROM social_platform_targets WHERE id = %s", (target["id"],))["status"] == "published"
    assert [a["slug"] for a in blog.feed()["articles"]] == [target["options"]["slug"]]


def test_review_page_no_longer_claims_platforms_post_now(owner, dest):
    item, _ = file(owner, dest)
    location = client_for(owner).post(f"/admin/review/{item['id']}/approve",
                                      follow_redirects=False).headers["location"]
    assert "post+now" not in location


def test_an_article_with_a_problem_is_not_sent(owner, dest):
    item, target = file(owner, dest, category="news")
    client_for(owner).post(f"/admin/review/{item['id']}/approve", follow_redirects=False)
    assert one("SELECT 1 FROM jobs WHERE idempotency_key = %s", (f"publish:{target['id']}",)) is None
    assert blog.feed()["articles"] == []
