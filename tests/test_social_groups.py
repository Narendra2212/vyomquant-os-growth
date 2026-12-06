"""Destination groups: a named working set, and nothing more than that.

THE PROPERTY WORTH THE MOST HERE.

A group is a *selection*. Choosing one expands to exactly the destinations it holds and then
every per-destination gate runs as it always did: confirmation that this organisation may post
there, the bot's permissions, the community's minimum gap, promotional clearance. The danger a
feature like this introduces is a quiet second route past those gates — an operator who ticks one
box instead of nine stops reading the nine, so a group that could carry an unconfirmed subreddit
past the gate would be worse than no group at all.

So the tests below assert the gate still fires on a grouped destination, that a group cannot
reach another organisation's destinations, and that deleting a group destroys the selection and
nothing else.

The rest is ordinary: case-folded unique names, replace-the-whole-set membership, and a composer
that pre-ticks without hiding anything.
"""
import os
import secrets

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, main, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_destination_group_members, social_destination_groups,
          social_content_item_assets, social_clicks, social_platform_post_data,
          social_approvals, social_platform_targets, social_destinations,
          social_content_items, social_accounts, media_variants, media_assets, jobs,
          notifications, audit_log, users RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tg")
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def user(email="ed@vyomquant.in", role="editor", org_id=1):
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
              (email, email.split("@")[0], role, org_id))
    auth.CURRENT_USER.set(row)
    return row


@pytest.fixture
def editor():
    return user()


@pytest.fixture
def manager():
    return user("mgr@vyomquant.in", "manager")


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def account(platform="telegram", external_id=None, identity="brand", org_id=1):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, identity_key)
                  VALUES (%s,%s,%s,'VQ',%s) RETURNING *""",
               (org_id, platform, external_id or secrets.token_hex(4), identity))


def destination(acct, name="VQ News", *, confirmed=True, org_id=1):
    dest = social.create_destination(
        org_id=org_id, account_id=acct["id"], platform=acct["platform"],
        external_destination_id="@" + secrets.token_hex(4), destination_name=name,
        connection_mode="bot")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    if confirmed:
        q("""UPDATE social_destinations
                SET posting_confirmed_at = now(), posting_confirmed_by = %s
              WHERE id = %s""",
          ((auth.CURRENT_USER.get() or {}).get("id"), dest["id"]))
    return social.destination(dest["id"], org_id)


# =============================================================================================
# a group is a selection and not a permission
# =============================================================================================
class TestAGroupGrantsNothing:
    def test_a_grouped_destination_is_still_gated(self, editor):
        """The assertion this feature lives or dies on. Membership must not imply clearance."""
        unconfirmed = destination(account(), confirmed=False)
        group = social.create_group(1, "Launch set", "", editor)
        social.set_group_members(group["id"], 1, [unconfirmed["id"]])

        # The gate is unchanged and still refuses it.
        assert social.destination_block(
            social.destination(unconfirmed["id"], 1)) or social.pre_publish_block(
            {"org_id": 1, "item_id": 0, "platform": "telegram", "body": "x"},
            social.destination(unconfirmed["id"], 1))

    def test_membership_does_not_confirm_posting(self, editor):
        unconfirmed = destination(account(), confirmed=False)
        group = social.create_group(1, "Launch set", "", editor)
        social.set_group_members(group["id"], 1, [unconfirmed["id"]])

        row = one("SELECT posting_confirmed_at FROM social_destinations WHERE id = %s",
                  (unconfirmed["id"],))
        assert row["posting_confirmed_at"] is None

    def test_a_group_cannot_reach_another_organisations_destination(self, editor):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        theirs = destination(account(org_id=2), org_id=2)
        group = social.create_group(1, "Launch set", "", editor)

        with pytest.raises(ValueError) as exc:
            social.set_group_members(group["id"], 1, [theirs["id"]])

        assert str(theirs["id"]) in str(exc.value)
        assert one("SELECT count(*) AS n FROM social_destination_group_members")["n"] == 0

    def test_another_organisations_group_cannot_be_edited(self, editor):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        mine = destination(account())
        group = social.create_group(1, "Launch set", "", editor)

        with pytest.raises(ValueError) as exc:
            social.set_group_members(group["id"], 2, [mine["id"]])

        assert "does not belong" in str(exc.value)

    def test_another_organisations_group_is_invisible(self, editor):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        outsider = user("out@o.test", "owner", org_id=2)
        theirs = social.create_group(2, "Their set", "", outsider)
        auth.CURRENT_USER.set(editor)
        ours = social.create_group(1, "Our set", "", editor)

        assert [g["name"] for g in social.list_groups(1)] == ["Our set"]
        assert [g["name"] for g in social.list_groups(2)] == ["Their set"]
        # Each id is readable under its own organisation and invisible under the other. Asserting
        # it both ways round matters: a scope check that only ever reads the owning organisation
        # passes whether or not the predicate is there.
        assert social.group(ours["id"], 1) is not None
        assert social.group(ours["id"], 2) is None
        assert social.group(theirs["id"], 1) is None


# =============================================================================================
# naming
# =============================================================================================
class TestNaming:
    def test_a_duplicate_name_is_refused_case_insensitively(self, editor):
        """Two groups differing only in case is a mistake every time, and the operator who made
        it cannot see which one they selected."""
        social.create_group(1, "Launch set", "", editor)
        with pytest.raises(ValueError) as exc:
            social.create_group(1, "LAUNCH SET", "", editor)
        assert "already exists" in str(exc.value)

    def test_an_empty_name_is_refused(self, editor):
        with pytest.raises(ValueError):
            social.create_group(1, "   ", "", editor)

    def test_an_over_long_name_is_refused_rather_than_truncated(self, editor):
        with pytest.raises(ValueError) as exc:
            social.create_group(1, "x" * 81, "", editor)
        assert "80" in str(exc.value)

    def test_the_same_name_in_two_organisations_is_fine(self, editor):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        social.create_group(1, "Launch set", "", editor)
        assert social.create_group(2, "Launch set", "", editor)["org_id"] == 2


# =============================================================================================
# membership
# =============================================================================================
class TestMembership:
    def test_members_are_replaced_not_merged(self, editor):
        acct = account()
        one_dest, two, three = (destination(acct, "A"), destination(acct, "B"),
                                destination(acct, "C"))
        group = social.create_group(1, "Set", "", editor)

        social.set_group_members(group["id"], 1, [one_dest["id"], two["id"]])
        members = social.set_group_members(group["id"], 1, [three["id"]])

        assert [m["id"] for m in members] == [three["id"]]

    def test_a_repeated_destination_is_kept_once(self, editor):
        dest = destination(account())
        group = social.create_group(1, "Set", "", editor)

        members = social.set_group_members(group["id"], 1, [dest["id"], dest["id"]])

        assert len(members) == 1

    def test_an_empty_list_empties_the_group(self, editor):
        dest = destination(account())
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1, [dest["id"]])

        assert social.set_group_members(group["id"], 1, []) == []
        assert social.list_groups(1)[0]["members"] == 0

    def test_the_member_count_comes_back_with_the_listing(self, editor):
        acct = account()
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1,
                                 [destination(acct, "A")["id"], destination(acct, "B")["id"]])

        assert social.list_groups(1)[0]["members"] == 2

    def test_deleting_a_destination_removes_it_from_every_group(self, editor):
        """A group holding a destination that no longer exists would publish to fewer places
        than its name promises, and nothing would say so."""
        acct = account()
        kept, gone = destination(acct, "A"), destination(acct, "B")
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1, [kept["id"], gone["id"]])

        q("DELETE FROM social_destinations WHERE id = %s", (gone["id"],))

        assert [m["id"] for m in social.group_destinations(group["id"], 1)] == [kept["id"]]


# =============================================================================================
# deletion
# =============================================================================================
class TestDeletion:
    def test_deleting_a_group_destroys_the_selection_and_nothing_else(self, editor):
        dest = destination(account())
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1, [dest["id"]])

        assert social.delete_group(group["id"], 1) is True

        assert social.group(group["id"], 1) is None
        assert one("SELECT count(*) AS n FROM social_destination_group_members")["n"] == 0
        # The destination and its account survive, which is the whole reason deletion is safe.
        assert social.destination(dest["id"], 1) is not None

    def test_deleting_another_organisations_group_does_nothing(self, editor):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        group = social.create_group(1, "Set", "", editor)

        assert social.delete_group(group["id"], 2) is False
        assert social.group(group["id"], 1) is not None


# =============================================================================================
# the surface
# =============================================================================================
class TestSurface:
    def test_an_editor_can_create_a_group_through_the_form(self, editor):
        client = client_for(editor)
        reply = client.post("/admin/social/groups/create",
                            data={"name": "Launch set", "description": "all three"},
                            follow_redirects=False)

        assert reply.status_code == 303
        assert [g["name"] for g in social.list_groups(1)] == ["Launch set"]

    def test_a_viewer_cannot_create_a_group(self):
        viewer = user("v@vyomquant.in", "viewer")
        reply = client_for(viewer).post("/admin/social/groups/create",
                                        data={"name": "Launch set"},
                                        follow_redirects=False)

        assert reply.status_code in (303, 403)
        assert social.list_groups(1) == []

    def test_a_viewer_is_not_offered_the_groups_link(self):
        """A 403 is a worse answer than not offering the link: the page is nothing but forms."""
        viewer = user("v@vyomquant.in", "viewer")
        body = client_for(viewer).get("/admin/social").text

        assert "/admin/social/groups" not in body

    def test_an_editor_is_offered_the_groups_link(self, editor):
        body = client_for(editor).get("/admin/social").text
        assert "/admin/social/groups" in body

    def test_the_membership_editor_lists_every_destination_not_only_members(self, editor):
        """Seeing what is *not* in the group is the half an operator most often got wrong."""
        acct = account()
        inside, outside = destination(acct, "Inside"), destination(acct, "Outside")
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1, [inside["id"]])

        body = client_for(editor).get("/admin/social/groups").text

        assert "Inside" in body and "Outside" in body
        assert f'value="{inside["id"]}" checked' in body
        assert f'value="{outside["id"]}" checked' not in body

    def test_a_duplicate_name_through_the_form_reports_rather_than_raises(self, editor):
        social.create_group(1, "Launch set", "", editor)
        reply = client_for(editor).post("/admin/social/groups/create",
                                        data={"name": "launch set"},
                                        follow_redirects=False)

        assert reply.status_code == 303
        assert "error=" in reply.headers["location"]
        assert len(social.list_groups(1)) == 1

    def test_the_groups_page_says_so_when_there_are_no_destinations(self, editor):
        body = client_for(editor).get("/admin/social/groups").text
        assert "No destination is configured" in body


# =============================================================================================
# the composer
# =============================================================================================
class TestComposer:
    def test_a_group_pre_ticks_its_members(self, editor):
        acct = account()
        inside, outside = destination(acct, "Inside"), destination(acct, "Outside")
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1, [inside["id"]])

        body = client_for(editor).get(f"/admin/social/compose?group={group['id']}").text

        assert f'value="{inside["id"]}" checked' in body
        assert f'value="{outside["id"]}" checked' not in body

    def test_a_group_narrows_the_selection_but_never_the_list(self, editor):
        """A group that omitted a place must not hide it; an operator cannot correct a choice
        they cannot see."""
        acct = account()
        destination(acct, "Inside")
        outside = destination(acct, "Outside")
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1,
                                 [social.list_destinations(1)[0]["id"]])

        body = client_for(editor).get(f"/admin/social/compose?group={group['id']}").text

        assert "Outside" in body
        assert str(outside["id"]) in body

    def test_the_composer_states_that_a_group_permits_nothing(self, editor):
        dest = destination(account())
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1, [dest["id"]])

        body = client_for(editor).get(f"/admin/social/compose?group={group['id']}").text

        assert "does not permit" in body

    def test_an_unknown_group_is_ignored_rather_than_erroring(self, editor):
        """A stale bookmark should open the composer, not a 404."""
        destination(account())
        reply = client_for(editor).get("/admin/social/compose?group=999999")

        assert reply.status_code == 200

    def test_another_organisations_group_cannot_pre_tick_anything(self, editor):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        outsider = user("out@o.test", "owner", org_id=2)
        theirs = social.create_group(2, "Theirs", "", outsider)
        auth.CURRENT_USER.set(editor)
        mine = destination(account())

        body = client_for(editor).get(f"/admin/social/compose?group={theirs['id']}").text

        # Their group is not ours, so it selects nothing and the normal default applies.
        assert "is pre-selected" not in body
        assert str(mine["id"]) in body

    def test_with_no_group_chosen_the_ready_destinations_are_ticked_as_before(self, editor):
        ready = destination(account(), "Ready")
        held = destination(account(external_id="b"), "Held", confirmed=False)

        body = client_for(editor).get("/admin/social/compose").text

        assert f'value="{ready["id"]}" checked' in body
        assert f'value="{held["id"]}" checked' not in body

    def test_a_grouped_destination_the_gate_blocks_is_ticked_beside_its_reason(self, editor):
        """The operator asked for that set. Hiding the problem is worse than showing it."""
        held = destination(account(), "Held", confirmed=False)
        group = social.create_group(1, "Set", "", editor)
        social.set_group_members(group["id"], 1, [held["id"]])

        body = client_for(editor).get(f"/admin/social/compose?group={group['id']}").text

        assert f'value="{held["id"]}" checked' in body
        assert "pill bad" in body
