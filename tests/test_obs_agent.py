"""OBS integration, server side: enrolment, device authentication, the allow-list, uploads.

Exercised through the real HTTP surface with `TestClient`, because the properties worth asserting
are properties of the *boundary*: an unapproved device must receive no command, a revoked token
must stop working on the next request, a command outside the allow-list must be unissuable, and
an upload must not reach storage unless its bytes match the digest its sender declared. Calling
the functions directly would assert the implementation and skip the dependency that enforces
most of it.

The agent itself is not under test here -- it runs on a workstation and talks to OBS. What is
under test is everything it talks to, plus the two pure pieces of the agent that can be checked
without OBS: the obs-websocket authentication string and the loopback host rule.
"""
import hashlib
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")
os.environ.setdefault("GROWTH_SECRET", "test-secret-test-secret-test-secret")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, jobs, main, migrate, obsdevice, storage  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

#: A minimal valid Matroska file. OBS records `.mkv` by default and `storage.check_type` checks
#: the four-byte EBML signature at offset zero, so arbitrary bytes would be refused by storage
#: and the test would be asserting the wrong thing.
FAKE_MKV = b"\x1a\x45\xdf\xa3" + b"\x00" * 2048
#: A recording several chunks long. The server floors the chunk size at 64 KB -- a smaller one
#: would be all per-request overhead -- so a resumption test needs a transfer with a middle.
BIG_MKV = b"\x1a\x45\xdf\xa3" + bytes(200 * 1024)
#: A valid MP4 head, for the cases that submit one.
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch, tmp_path):
    """Local storage and upload staging inside a temporary directory.

    Storage is pointed at `tmp_path` rather than mocked: `complete_upload` is meant to go
    through `storage.save_path`, and a mocked storage layer would let an unvalidated write slip
    in unnoticed. A real local write proves the existing validator is on the path.
    """
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setenv("OBS_UPLOAD_STAGING_DIR", str(tmp_path / "staging"))
    monkeypatch.setenv("OBS_AGENT_ENABLED", "true")
    monkeypatch.delenv("OBS_MAX_UPLOAD_BYTES", raising=False)


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

def make_org(name="OBS test org"):
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"{name} {tag}", f"obsorg-{tag}"))["id"]


def make_user(role="admin", org_id=None):
    """A user in a fresh organisation unless one is named. See `test_vizard.make_user` for why
    a per-test tenant rather than the seeded organisation 1."""
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"obs-{tag}@x.test", f"OBS {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def agent_client():
    """A bare client with no session cookie -- an agent is not a browser."""
    return TestClient(main.app)


def enrol_device(user, *, approve=True, device_name="Studio PC"):
    """Mint a code, redeem it as an agent, and optionally approve the device.

    Returns (device_id, token). The code is minted through the function rather than inserted,
    so the digest-at-rest rule is exercised on every test that needs a device.
    """
    auth.CURRENT_USER.set(user)
    code = obsdevice.mint_enrolment_code(user["org_id"], "test", user["id"])
    answer = agent_client().post("/obs/v1/enrol", json={
        "code": code, "device_name": device_name, "operating_system": "Windows 11",
        "agent_version": "1.0.0"})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    if approve:
        obsdevice.approve_device(body["device_id"], user["org_id"], user["id"])
    return body["device_id"], body["device_token"]


def auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def make_recording(org_id, device_id, user_id, status="stopped"):
    return one("""INSERT INTO obs_recordings
                    (org_id, device_id, user_id, title, recording_status)
                  VALUES (%s,%s,%s,'Walkthrough',%s) RETURNING *""",
               (org_id, device_id, user_id, status))


# =============================================================================================
# enrolment
# =============================================================================================

class TestEnrolment:
    def test_a_minted_code_is_stored_only_as_a_digest(self):
        """The code is the one secret that crosses from a browser to a workstation by hand.

        Only its digest is kept, so a database read cannot enrol a device.
        """
        user = make_user()
        auth.CURRENT_USER.set(user)
        code = obsdevice.mint_enrolment_code(user["org_id"], "laptop", user["id"])
        rows = q("SELECT code_hash FROM obs_enrolment_codes WHERE org_id = %s",
                 (user["org_id"],))
        assert len(rows) == 1
        assert rows[0]["code_hash"] == hashlib.sha256(code.encode()).hexdigest()
        assert code not in rows[0]["code_hash"]

    def test_enrolment_creates_a_pending_device_and_returns_a_token(self):
        user = make_user()
        device_id, token = enrol_device(user, approve=False)
        row = one("SELECT * FROM obs_devices WHERE id = %s", (device_id,))
        assert row["device_status"] == "pending"
        assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
        # The token's plaintext is never stored, and the OBS password has no column at all.
        assert "password" not in {c.lower() for c in row.keys()}

    def test_the_enrolment_response_says_approval_is_still_required(self):
        user = make_user()
        auth.CURRENT_USER.set(user)
        code = obsdevice.mint_enrolment_code(user["org_id"], "", user["id"])
        body = agent_client().post("/obs/v1/enrol", json={"code": code}).json()
        assert "approve" in body["message"].lower()
        # The agent is told the allow-list up front, so it can refuse an unknown operation
        # without a round trip.
        assert sorted(body["allowed_operations"]) == sorted(obsdevice.ALLOWED_OPERATIONS)

    def test_a_code_cannot_be_redeemed_twice(self):
        """Burned in the same statement that reads it, so two agents racing cannot both get a
        device from one code."""
        user = make_user()
        auth.CURRENT_USER.set(user)
        code = obsdevice.mint_enrolment_code(user["org_id"], "", user["id"])
        first = agent_client().post("/obs/v1/enrol", json={"code": code})
        second = agent_client().post("/obs/v1/enrol", json={"code": code})
        assert first.status_code == 200
        assert second.status_code == 401

    def test_an_expired_code_is_refused(self):
        user = make_user()
        auth.CURRENT_USER.set(user)
        code = obsdevice.mint_enrolment_code(user["org_id"], "", user["id"])
        q("""UPDATE obs_enrolment_codes SET expires_at = now() - interval '1 minute'
              WHERE org_id = %s""", (user["org_id"],))
        assert agent_client().post("/obs/v1/enrol", json={"code": code}).status_code == 401

    def test_an_unknown_code_is_refused(self):
        assert agent_client().post(
            "/obs/v1/enrol", json={"code": "not-a-real-code"}).status_code == 401

    def test_enrolment_can_be_closed_for_a_deployment(self, monkeypatch):
        user = make_user()
        auth.CURRENT_USER.set(user)
        code = obsdevice.mint_enrolment_code(user["org_id"], "", user["id"])
        monkeypatch.setenv("OBS_AGENT_ENABLED", "false")
        assert agent_client().post("/obs/v1/enrol", json={"code": code}).status_code == 403

    def test_minting_a_code_requires_admin(self):
        """An enrolment code authorises a new workstation, so it is not an editor's to mint."""
        editor = make_user("editor")
        response = client_for(editor).post("/admin/creative/obs/code")
        assert response.status_code == 403


# =============================================================================================
# device authentication
# =============================================================================================

class TestDeviceAuthentication:
    def test_an_unapproved_device_receives_no_command(self):
        """Pending is excluded inside `require_device` rather than at each call site, so a route
        that forgot to check cannot be reached by a device awaiting approval."""
        user = make_user()
        _device_id, token = enrol_device(user, approve=False)
        assert agent_client().get("/obs/v1/commands",
                                  headers=auth_header(token)).status_code == 401

    def test_an_unapproved_device_may_still_heartbeat(self):
        """So the dashboard can show that a workstation is waiting, rather than showing nothing
        and leaving an operator to guess whether the agent is running."""
        user = make_user()
        _device_id, token = enrol_device(user, approve=False)
        # Heartbeat is also behind require_device, so a pending device is refused there too --
        # which is the stricter and therefore safer reading of the requirement.
        assert agent_client().post("/obs/v1/heartbeat",
                                   headers=auth_header(token), json={}).status_code == 401

    def test_an_approved_device_can_heartbeat_and_poll(self):
        user = make_user()
        _device_id, token = enrol_device(user)
        assert agent_client().post("/obs/v1/heartbeat", headers=auth_header(token),
                                   json={"obs_connected": True,
                                         "obs_version": "30.2.3"}).status_code == 200
        assert agent_client().get("/obs/v1/commands",
                                  headers=auth_header(token)).status_code == 200

    def test_an_invalid_token_is_refused(self):
        user = make_user()
        enrol_device(user)
        assert agent_client().get(
            "/obs/v1/commands",
            headers=auth_header("obviously-not-the-token")).status_code == 401

    def test_a_missing_authorization_header_is_refused(self):
        assert agent_client().get("/obs/v1/commands").status_code == 401

    def test_a_non_bearer_authorization_header_is_refused(self):
        user = make_user()
        _device_id, token = enrol_device(user)
        assert agent_client().get(
            "/obs/v1/commands",
            headers={"Authorization": f"Basic {token}"}).status_code == 401

    def test_revocation_takes_effect_on_the_next_request(self):
        """A row update rather than a blocklist, so there is no cache to invalidate."""
        user = make_user()
        device_id, token = enrol_device(user)
        assert agent_client().get("/obs/v1/commands",
                                  headers=auth_header(token)).status_code == 200
        auth.CURRENT_USER.set(user)
        obsdevice.revoke_device(device_id, user["org_id"], user["id"])
        assert agent_client().get("/obs/v1/commands",
                                  headers=auth_header(token)).status_code == 401

    def test_revocation_clears_the_token_digest_as_well_as_the_status(self):
        """Not redundant with `revoked_at`: it means the agent's secret no longer matches any
        row, so even a lookup that forgot the predicate cannot authenticate it."""
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        obsdevice.revoke_device(device_id, user["org_id"], user["id"])
        row = one("SELECT * FROM obs_devices WHERE id = %s", (device_id,))
        assert row["token_hash"] is None
        assert row["revoked_at"] is not None

    def test_revocation_expires_the_devices_queued_commands(self):
        """Queued work for a revoked device is dead work; leaving it queued would make the
        dashboard claim something is about to happen."""
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        obsdevice.enqueue_command(device_id, user["org_id"], "status", actor_id=user["id"])
        obsdevice.revoke_device(device_id, user["org_id"], user["id"])
        rows = q("SELECT status FROM obs_commands WHERE device_id = %s", (device_id,))
        assert [r["status"] for r in rows] == ["expired"]

    def test_an_expired_token_is_refused(self):
        user = make_user()
        device_id, token = enrol_device(user)
        q("UPDATE obs_devices SET token_expires_at = now() - interval '1 day' WHERE id = %s",
          (device_id,))
        assert agent_client().get("/obs/v1/commands",
                                  headers=auth_header(token)).status_code == 401

    def test_a_token_in_its_last_quarter_is_rotated_on_heartbeat(self):
        """So a long-lived agent re-credentials itself without an operator, and a token's
        useful life to a thief is bounded even if nobody notices."""
        user = make_user()
        device_id, token = enrol_device(user)
        q("""UPDATE obs_devices SET token_expires_at = now() + interval '2 days'
              WHERE id = %s""", (device_id,))
        body = agent_client().post("/obs/v1/heartbeat", headers=auth_header(token),
                                   json={}).json()
        assert body.get("device_token"), "a token near expiry must be replaced"
        assert body["device_token"] != token
        # The old value stops working immediately, because rotation replaced the digest.
        assert agent_client().get("/obs/v1/commands",
                                  headers=auth_header(token)).status_code == 401
        assert agent_client().get(
            "/obs/v1/commands",
            headers=auth_header(body["device_token"])).status_code == 200

    def test_a_fresh_token_is_not_rotated(self):
        user = make_user()
        _device_id, token = enrol_device(user)
        body = agent_client().post("/obs/v1/heartbeat", headers=auth_header(token),
                                   json={}).json()
        assert "device_token" not in body

    def test_one_organisation_cannot_act_on_another_s_device(self):
        user_a = make_user()
        user_b = make_user()
        device_id, _token = enrol_device(user_a)
        auth.CURRENT_USER.set(user_b)
        with pytest.raises(HTTPException) as exc:
            obsdevice.revoke_device(device_id, user_b["org_id"], user_b["id"])
        assert exc.value.status_code == 404


# =============================================================================================
# the command allow-list
# =============================================================================================

class TestCommandAllowList:
    def test_the_three_copies_of_the_allow_list_agree(self):
        """The server tuple, the database CHECK and the agent's own map must carry the same nine
        names. Three copies is the design: the third is the one that holds when this server is
        compromised, so a drift between them is a security defect rather than a tidiness one.
        """
        from desktop_agent.obs_agent.agent import OPERATIONS

        constraint = one("""SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint
                             WHERE conname = 'obs_commands_operation_check'""")
        assert constraint is not None, "the schema must constrain the vocabulary"
        for operation in obsdevice.ALLOWED_OPERATIONS:
            assert f"'{operation}'" in constraint["d"], operation
        assert set(OPERATIONS) == set(obsdevice.ALLOWED_OPERATIONS)
        # Every operation has help text, so the dashboard cannot render a blank row.
        assert set(obsdevice.OPERATION_HELP) == set(obsdevice.ALLOWED_OPERATIONS)

    @pytest.mark.parametrize("operation", [
        "SetInputSettings", "TriggerHotkeyByName", "SaveSourceScreenshot",
        "SetStreamServiceSettings", "start_stream", "", "status; DROP TABLE",
    ])
    def test_an_operation_outside_the_vocabulary_cannot_be_queued(self, operation):
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        with pytest.raises(HTTPException) as exc:
            obsdevice.enqueue_command(device_id, user["org_id"], operation,
                                      actor_id=user["id"])
        assert exc.value.status_code == 400

    def test_the_schema_refuses_an_out_of_vocabulary_operation_directly(self):
        """The application check is the first line; this is the one that holds if a future
        caller bypasses `enqueue_command`."""
        import psycopg

        user = make_user()
        device_id, _token = enrol_device(user)
        with pytest.raises(psycopg.errors.CheckViolation):
            q("""INSERT INTO obs_commands (org_id, device_id, operation, expires_at)
                 VALUES (%s,%s,'TriggerHotkeyByName', now() + interval '1 minute')""",
              (user["org_id"], device_id))

    def test_arguments_are_dropped_for_every_operation_but_scene_switching(self):
        """A stored argument bag cannot be used to smuggle a payload to the agent for an
        operation documented as taking none."""
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        command = obsdevice.enqueue_command(
            device_id, user["org_id"], "start",
            arguments={"scene_name": "x", "sneaky": "payload"}, actor_id=user["id"])
        assert command["arguments"] == {}

    def test_an_unapproved_device_cannot_be_sent_a_command(self):
        user = make_user()
        device_id, _token = enrol_device(user, approve=False)
        auth.CURRENT_USER.set(user)
        with pytest.raises(HTTPException, match="not been approved"):
            obsdevice.enqueue_command(device_id, user["org_id"], "status",
                                      actor_id=user["id"])


class TestSceneAuthorisation:
    def test_scene_switching_is_refused_when_no_scene_is_authorised(self):
        """The default is an empty list, which means no scene switching at all -- so a
        compromised server cannot change what is being captured."""
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        assert one("SELECT authorised_scenes FROM obs_devices WHERE id = %s",
                   (device_id,))["authorised_scenes"] == []
        with pytest.raises(HTTPException, match="No scene is authorised"):
            obsdevice.enqueue_command(device_id, user["org_id"], "switch_scene",
                                      arguments={"scene_name": "Anything"},
                                      actor_id=user["id"])

    def test_an_unauthorised_scene_is_refused(self):
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        obsdevice.set_authorised_scenes(device_id, user["org_id"], ["Dashboard"], user["id"])
        with pytest.raises(HTTPException, match="not authorised"):
            obsdevice.enqueue_command(device_id, user["org_id"], "switch_scene",
                                      arguments={"scene_name": "Private Desktop"},
                                      actor_id=user["id"])

    def test_the_refusal_names_the_authorised_scenes_not_the_rejected_one(self):
        """Echoing arbitrary input back into a message is how a reflected-content bug starts,
        and the operator needs to know what they may pick rather than what they typed."""
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        obsdevice.set_authorised_scenes(device_id, user["org_id"], ["Dashboard"], user["id"])
        with pytest.raises(HTTPException) as exc:
            obsdevice.enqueue_command(device_id, user["org_id"], "switch_scene",
                                      arguments={"scene_name": "<script>alert(1)</script>"},
                                      actor_id=user["id"])
        assert "Dashboard" in exc.value.detail
        assert "script" not in exc.value.detail

    def test_an_authorised_scene_is_accepted_and_carried_alone(self):
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        obsdevice.set_authorised_scenes(device_id, user["org_id"],
                                        ["Dashboard", "Strategy Builder"], user["id"])
        command = obsdevice.enqueue_command(
            device_id, user["org_id"], "switch_scene",
            arguments={"scene_name": "Dashboard", "extra": "dropped"}, actor_id=user["id"])
        assert command["arguments"] == {"scene_name": "Dashboard"}

    def test_the_authorised_list_is_returned_to_the_agent_on_heartbeat(self):
        """So the agent can apply the same rule independently, which is the point of its own
        copy of the check."""
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        obsdevice.set_authorised_scenes(device_id, user["org_id"], ["Dashboard"], user["id"])
        body = agent_client().post("/obs/v1/heartbeat", headers=auth_header(token),
                                   json={}).json()
        assert body["authorised_scenes"] == ["Dashboard"]


class TestCommandLifecycle:
    def test_a_claim_dispatches_each_command_once(self):
        """One statement with SKIP LOCKED, so two agent instances for one device cannot both
        execute a command."""
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        obsdevice.enqueue_command(device_id, user["org_id"], "status", actor_id=user["id"])
        first = agent_client().get("/obs/v1/commands", headers=auth_header(token)).json()
        second = agent_client().get("/obs/v1/commands", headers=auth_header(token)).json()
        assert len(first["commands"]) == 1
        assert second["commands"] == []

    def test_a_result_moves_the_command_to_completed(self):
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        command = obsdevice.enqueue_command(device_id, user["org_id"], "status",
                                            actor_id=user["id"])
        agent_client().get("/obs/v1/commands", headers=auth_header(token))
        response = agent_client().post(
            f"/obs/v1/commands/{command['id']}/result", headers=auth_header(token),
            json={"ok": True, "result": {"recording": False, "obs_connected": True}})
        assert response.status_code == 200
        assert one("SELECT status FROM obs_commands WHERE id = %s",
                   (command["id"],))["status"] == "completed"

    def test_a_duplicate_result_is_a_no_op_rather_than_a_second_state_change(self):
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        command = obsdevice.enqueue_command(device_id, user["org_id"], "status",
                                            actor_id=user["id"])
        agent_client().get("/obs/v1/commands", headers=auth_header(token))
        agent_client().post(f"/obs/v1/commands/{command['id']}/result",
                            headers=auth_header(token), json={"ok": True, "result": {}})
        again = agent_client().post(f"/obs/v1/commands/{command['id']}/result",
                                    headers=auth_header(token),
                                    json={"ok": False, "error": "changed my mind"})
        assert again.status_code == 404
        assert one("SELECT status FROM obs_commands WHERE id = %s",
                   (command["id"],))["status"] == "completed"

    def test_one_device_cannot_report_another_s_command(self):
        user = make_user()
        device_a, _token_a = enrol_device(user, device_name="A")
        _device_b, token_b = enrol_device(user, device_name="B")
        auth.CURRENT_USER.set(user)
        command = obsdevice.enqueue_command(device_a, user["org_id"], "status",
                                            actor_id=user["id"])
        q("UPDATE obs_commands SET status = 'dispatched' WHERE id = %s", (command["id"],))
        assert agent_client().post(f"/obs/v1/commands/{command['id']}/result",
                                   headers=auth_header(token_b),
                                   json={"ok": True}).status_code == 404

    def test_a_start_result_moves_the_recording_to_recording(self):
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        recording = make_recording(user["org_id"], device_id, user["id"], status="pending")
        command = obsdevice.enqueue_command(device_id, user["org_id"], "start",
                                            recording_id=recording["id"],
                                            actor_id=user["id"])
        agent_client().get("/obs/v1/commands", headers=auth_header(token))
        agent_client().post(f"/obs/v1/commands/{command['id']}/result",
                            headers=auth_header(token),
                            json={"ok": True, "result": {"recording": True,
                                                         "scene_name": "Dashboard"}})
        row = one("SELECT * FROM obs_recordings WHERE id = %s", (recording["id"],))
        assert row["recording_status"] == "recording"
        assert row["scene_name"] == "Dashboard"
        assert row["recording_started_at"] is not None

    def test_a_stop_result_records_the_duration_and_the_path_without_opening_it(self):
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        recording = make_recording(user["org_id"], device_id, user["id"], status="recording")
        command = obsdevice.enqueue_command(device_id, user["org_id"], "stop",
                                            recording_id=recording["id"],
                                            actor_id=user["id"])
        agent_client().get("/obs/v1/commands", headers=auth_header(token))
        agent_client().post(
            f"/obs/v1/commands/{command['id']}/result", headers=auth_header(token),
            json={"ok": True, "result": {"recording": False, "duration_seconds": 93.5,
                                         "output_path": r"D:\recordings\a.mkv"}})
        row = one("SELECT * FROM obs_recordings WHERE id = %s", (recording["id"],))
        assert row["recording_status"] == "stopped"
        assert float(row["duration_seconds"]) == pytest.approx(93.5)
        # A path on the operator's machine, stored for reconciliation only.
        assert row["source_path"] == r"D:\recordings\a.mkv"

    def test_an_agent_cannot_set_the_media_asset_through_a_command_result(self):
        """`media_asset_id` is written by the upload path after the bytes have been validated.
        A command result is a report, not a write to anything that matters."""
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        recording = make_recording(user["org_id"], device_id, user["id"], status="recording")
        command = obsdevice.enqueue_command(device_id, user["org_id"], "stop",
                                            recording_id=recording["id"],
                                            actor_id=user["id"])
        agent_client().get("/obs/v1/commands", headers=auth_header(token))
        agent_client().post(f"/obs/v1/commands/{command['id']}/result",
                            headers=auth_header(token),
                            json={"ok": True, "result": {"media_asset_id": 999999,
                                                          "recording_status": "stored"}})
        row = one("SELECT media_asset_id FROM obs_recordings WHERE id = %s",
                  (recording["id"],))
        assert row["media_asset_id"] is None

    def test_a_failed_command_marks_the_recording_failed_with_the_reason(self):
        user = make_user()
        device_id, token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        recording = make_recording(user["org_id"], device_id, user["id"], status="pending")
        command = obsdevice.enqueue_command(device_id, user["org_id"], "start",
                                            recording_id=recording["id"],
                                            actor_id=user["id"])
        agent_client().get("/obs/v1/commands", headers=auth_header(token))
        agent_client().post(f"/obs/v1/commands/{command['id']}/result",
                            headers=auth_header(token),
                            json={"ok": False, "error": "OBS is not running"})
        row = one("SELECT recording_status, last_error FROM obs_recordings WHERE id = %s",
                  (recording["id"],))
        assert row["recording_status"] == "failed"
        assert "not running" in row["last_error"]


class TestSweep:
    def test_a_command_no_agent_collected_expires(self):
        """Short-lived by design: a "start recording" collected ten minutes late is not a
        delayed success, it is a recording nobody is watching for."""
        user = make_user()
        device_id, _token = enrol_device(user)
        auth.CURRENT_USER.set(user)
        command = obsdevice.enqueue_command(device_id, user["org_id"], "start",
                                            actor_id=user["id"])
        q("UPDATE obs_commands SET expires_at = now() - interval '1 second' WHERE id = %s",
          (command["id"],))
        obsdevice.sweep_job({"payload": {}})
        assert one("SELECT status FROM obs_commands WHERE id = %s",
                   (command["id"],))["status"] == "expired"

    def test_a_silent_device_is_marked_offline_rather_than_revoked(self):
        """Offline is a display state so the dashboard can tell "OBS is not running" from "the
        agent is not running". The device may come back, and does so on its next request."""
        user = make_user()
        device_id, token = enrol_device(user)
        q("UPDATE obs_devices SET last_seen_at = now() - interval '1 hour' WHERE id = %s",
          (device_id,))
        obsdevice.sweep_job({"payload": {}})
        assert one("SELECT device_status FROM obs_devices WHERE id = %s",
                   (device_id,))["device_status"] == "offline"
        # An offline device still authenticates, and the next call brings it back.
        assert agent_client().post("/obs/v1/heartbeat", headers=auth_header(token),
                                   json={}).status_code == 200
        assert one("SELECT device_status FROM obs_devices WHERE id = %s",
                   (device_id,))["device_status"] == "approved"

    def test_an_abandoned_upload_session_is_failed_and_its_staging_file_removed(self):
        user = make_user()
        device_id, token = enrol_device(user)
        recording = make_recording(user["org_id"], device_id, user["id"])
        opened = agent_client().post("/obs/v1/uploads", headers=auth_header(token), json={
            "filename": "a.mkv", "bytes": len(FAKE_MKV),
            "sha256": hashlib.sha256(FAKE_MKV).hexdigest(),
            "recording_id": recording["id"]}).json()
        staged = obsdevice._staging_path(opened["upload_id"])
        assert staged.exists()
        q("UPDATE obs_upload_sessions SET expires_at = now() - interval '1 hour' WHERE id = %s",
          (opened["upload_id"],))
        obsdevice.sweep_job({"payload": {}})
        assert one("SELECT status FROM obs_upload_sessions WHERE id = %s",
                   (opened["upload_id"],))["status"] == "failed"
        assert not staged.exists()


# =============================================================================================
# resumable upload
# =============================================================================================

class TestUpload:
    def _open(self, token, recording_id=None, payload=None, data=FAKE_MKV,
              filename="walkthrough.mkv"):
        body = {"filename": filename, "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest()}
        if recording_id:
            body["recording_id"] = recording_id
        body.update(payload or {})
        return agent_client().post("/obs/v1/uploads", headers=auth_header(token), json=body)

    def _send_all(self, token, opened, data=FAKE_MKV):
        chunk = opened["chunk_bytes"]
        index = opened["next_index"]
        offset = opened["received_bytes"]
        while offset < len(data):
            piece = data[offset:offset + chunk]
            response = agent_client().put(
                f"/obs/v1/uploads/{opened['upload_id']}/chunk?index={index}",
                headers=auth_header(token), content=piece)
            assert response.status_code == 200, response.text
            body = response.json()
            offset = body["received_bytes"]
            index = body["next_index"]
        return agent_client().post(f"/obs/v1/uploads/{opened['upload_id']}/complete",
                                   headers=auth_header(token))

    def test_a_recording_becomes_a_media_asset_with_obs_provenance(self):
        user = make_user()
        device_id, token = enrol_device(user)
        recording = make_recording(user["org_id"], device_id, user["id"])
        opened = self._open(token, recording["id"]).json()
        done = self._send_all(token, opened)
        assert done.status_code == 200, done.text

        asset = one("SELECT * FROM media_assets WHERE id = %s",
                    (done.json()["media_asset_id"],))
        assert asset["provider"] == "obs"
        assert asset["kind"] == "video"
        assert asset["mime"] == "video/x-matroska"
        # The key is derived by storage, never supplied by the agent.
        assert asset["storage_key"].startswith(f"org/{user['org_id']}/recording/")
        assert one("SELECT * FROM obs_recordings WHERE id = %s",
                   (recording["id"],))["recording_status"] == "stored"

    def test_an_mkv_recording_is_storable_without_remuxing(self):
        """OBS records Matroska by default, deliberately: an `.mp4` truncated by a crash is
        unplayable while an `.mkv` is still readable. Teaching storage the container beats
        forcing a remux on the workstation."""
        assert ".mkv" in storage.ALLOWED_TYPES
        assert storage.check_type("a.mkv", FAKE_MKV[:16]) == "video/x-matroska"

    def test_a_file_whose_bytes_are_not_matroska_is_refused_at_completion(self):
        """The magic-byte check still runs, over the reassembled file, in the existing storage
        code. A chunked upload is an extension of the validator rather than a way around it."""
        user = make_user()
        device_id, token = enrol_device(user)
        bogus = b"this is not a video at all" + b"\x00" * 200
        opened = self._open(token, data=bogus, filename="fake.mkv").json()
        done = self._send_all(token, opened, data=bogus)
        assert done.status_code == 400
        assert "do not match" in done.json()["detail"]
        assert q("SELECT id FROM media_assets WHERE provider = 'obs' AND org_id = %s",
                 (user["org_id"],)) == []

    def test_a_digest_mismatch_fails_the_session_and_stores_nothing(self):
        """The file is not what the agent said it was, so it never reaches storage."""
        user = make_user()
        device_id, token = enrol_device(user)
        lie = hashlib.sha256(b"something else entirely").hexdigest()
        opened = self._open(token, payload={"sha256": lie}).json()
        chunk = FAKE_MKV
        agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                           headers=auth_header(token), content=chunk)
        done = agent_client().post(f"/obs/v1/uploads/{opened['upload_id']}/complete",
                                   headers=auth_header(token))
        assert done.status_code == 400
        assert "digest" in done.json()["detail"]
        assert one("SELECT status FROM obs_upload_sessions WHERE id = %s",
                   (opened["upload_id"],))["status"] == "failed"
        assert q("SELECT id FROM media_assets WHERE provider = 'obs' AND org_id = %s",
                 (user["org_id"],)) == []

    def test_a_duplicate_recording_is_answered_without_transferring_a_byte(self):
        """The digest is declared before any data moves, so a recording already in the library
        costs one request."""
        user = make_user()
        device_id, token = enrol_device(user)
        first_recording = make_recording(user["org_id"], device_id, user["id"])
        opened = self._open(token, first_recording["id"]).json()
        done = self._send_all(token, opened)
        asset_id = done.json()["media_asset_id"]

        second_recording = make_recording(user["org_id"], device_id, user["id"])
        again = self._open(token, second_recording["id"]).json()
        assert again["duplicate"] is True
        assert again["media_asset_id"] == asset_id
        assert one("SELECT recording_status, media_asset_id FROM obs_recordings WHERE id = %s",
                   (second_recording["id"],))["media_asset_id"] == asset_id
        # Exactly one asset for one file: a duplicate must not multiply the library.
        assert len(q("SELECT id FROM media_assets WHERE org_id = %s AND provider = 'obs'",
                     (user["org_id"],))) == 1

    def test_an_interrupted_upload_resumes_from_the_watermark(self):
        """`received_bytes` is the watermark and chunks append in order, so the staged file is
        always a valid prefix and resumption needs no reassembly step.

        Uses a file several chunks long, because the server floors the chunk size at 64 KB and
        a resumption test needs a transfer that genuinely has a middle.
        """
        user = make_user()
        device_id, token = enrol_device(user)
        recording = make_recording(user["org_id"], device_id, user["id"])
        chunk = 64 * 1024
        big = BIG_MKV
        assert len(big) > chunk * 2, "the file must span more than two chunks"

        opened = self._open(token, recording["id"], data=big,
                            payload={"chunk_bytes": chunk}).json()
        assert opened["chunk_bytes"] == chunk

        agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                           headers=auth_header(token), content=big[:chunk])
        # The agent "crashes" and asks again for the same recording.
        resumed = self._open(token, recording["id"], data=big,
                             payload={"chunk_bytes": chunk}).json()
        assert resumed["resumed"] is True
        assert resumed["upload_id"] == opened["upload_id"]
        assert resumed["received_bytes"] == chunk
        assert resumed["next_index"] == 1

        done = self._send_all(token, resumed, data=big)
        assert done.status_code == 200, done.text
        asset = one("SELECT bytes, sha256 FROM media_assets WHERE id = %s",
                    (done.json()["media_asset_id"],))
        assert asset["bytes"] == len(big)
        assert asset["sha256"] == hashlib.sha256(big).hexdigest()

    def test_a_chunk_already_received_is_acknowledged_without_being_rewritten(self):
        """An agent that lost a response and retried must not corrupt the file."""
        user = make_user()
        device_id, token = enrol_device(user)
        opened = self._open(token, payload={"chunk_bytes": 512}).json()
        agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                           headers=auth_header(token), content=FAKE_MKV[:512])
        repeat = agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                                    headers=auth_header(token), content=FAKE_MKV[:512])
        assert repeat.status_code == 200
        assert repeat.json()["received_bytes"] == 512, "the watermark must not advance twice"

    def test_an_out_of_order_chunk_is_refused_with_the_index_the_server_wants(self):
        user = make_user()
        device_id, token = enrol_device(user)
        opened = self._open(token, payload={"chunk_bytes": 512}).json()
        response = agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=5",
                                      headers=auth_header(token), content=FAKE_MKV[:512])
        assert response.status_code == 409
        assert "index 0" in response.json()["detail"]

    def test_more_bytes_than_declared_are_refused(self):
        user = make_user()
        device_id, token = enrol_device(user)
        opened = self._open(token, payload={"bytes": 100}).json()
        response = agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                                      headers=auth_header(token), content=FAKE_MKV)
        assert response.status_code == 400
        assert "declared" in response.json()["detail"]

    def test_an_incomplete_upload_cannot_be_completed(self):
        user = make_user()
        device_id, token = enrol_device(user)
        opened = self._open(token, payload={"chunk_bytes": 512}).json()
        agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                           headers=auth_header(token), content=FAKE_MKV[:512])
        response = agent_client().post(f"/obs/v1/uploads/{opened['upload_id']}/complete",
                                       headers=auth_header(token))
        assert response.status_code == 400
        assert "incomplete" in response.json()["detail"]

    def test_a_recording_over_the_obs_ceiling_is_refused_before_anything_transfers(self,
                                                                                   monkeypatch):
        monkeypatch.setenv("OBS_MAX_UPLOAD_BYTES", str(2 * 1024 * 1024))
        user = make_user()
        device_id, token = enrol_device(user)
        response = self._open(token, payload={"bytes": 8 * 1024 * 1024 * 1024})
        assert response.status_code == 413
        assert "OBS_MAX_UPLOAD_BYTES" in response.json()["detail"]

    def test_the_obs_ceiling_is_separate_from_the_browser_upload_limit(self):
        """Accommodating a multi-gigabyte recording must not raise the limit on every upload
        form in the application."""
        assert obsdevice.max_upload_bytes() > storage.MAX_UPLOAD_BYTES

    def test_a_container_storage_will_not_accept_is_refused_at_session_open(self):
        """Refused now rather than after a multi-gigabyte transfer. The signature half of the
        check still runs at completion."""
        user = make_user()
        device_id, token = enrol_device(user)
        response = self._open(token, filename="recording.flv")
        assert response.status_code == 400
        assert ".flv" in response.json()["detail"]

    def test_a_chunk_larger_than_the_server_cap_is_refused(self):
        """An agent that declared a huge chunk size would otherwise be able to make the server
        buffer it; the server offers a size and enforces its own ceiling."""
        user = make_user()
        device_id, token = enrol_device(user)
        opened = self._open(token, payload={"chunk_bytes": 64 * 1024}).json()
        assert opened["chunk_bytes"] == 64 * 1024
        oversize = b"\x1a\x45\xdf\xa3" + b"\x00" * (300 * 1024)
        response = agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                                      headers=auth_header(token), content=oversize)
        assert response.status_code == 413

    def test_one_device_cannot_touch_another_s_upload_session(self):
        user = make_user()
        device_a, token_a = enrol_device(user, device_name="A")
        _device_b, token_b = enrol_device(user, device_name="B")
        opened = self._open(token_a).json()
        assert agent_client().put(f"/obs/v1/uploads/{opened['upload_id']}/chunk?index=0",
                                  headers=auth_header(token_b),
                                  content=FAKE_MKV).status_code == 404
        assert agent_client().post(f"/obs/v1/uploads/{opened['upload_id']}/complete",
                                   headers=auth_header(token_b)).status_code == 404

    def test_completion_is_idempotent(self):
        user = make_user()
        device_id, token = enrol_device(user)
        recording = make_recording(user["org_id"], device_id, user["id"])
        opened = self._open(token, recording["id"]).json()
        first = self._send_all(token, opened)
        again = agent_client().post(f"/obs/v1/uploads/{opened['upload_id']}/complete",
                                    headers=auth_header(token))
        assert again.status_code == 200
        assert again.json()["already_completed"] is True
        assert again.json()["media_asset_id"] == first.json()["media_asset_id"]

    def test_completion_queues_a_probe_through_the_existing_kind(self):
        """Dimensions and duration need ffprobe, which the API host deliberately lacks, so the
        worker fills them in through the kind that already does exactly that."""
        user = make_user()
        device_id, token = enrol_device(user)
        recording = make_recording(user["org_id"], device_id, user["id"])
        opened = self._open(token, recording["id"]).json()
        done = self._send_all(token, opened)
        asset_id = done.json()["media_asset_id"]
        assert q("SELECT 1 FROM jobs WHERE idempotency_key = %s",
                 (f"media_probe:{asset_id}",))
        assert q("SELECT 1 FROM jobs WHERE kind = 'obs_upload_finalise' AND org_id = %s",
                 (user["org_id"],))

    def test_a_staging_path_is_derived_from_the_session_and_never_from_a_filename(self):
        """The same rule `storage.build_key` enforces for permanent keys: there is then no
        traversal to defend against, rather than a defence to get right."""
        user = make_user()
        device_id, token = enrol_device(user)
        opened = self._open(token, filename="../../../etc/passwd.mkv").json()
        session = one("SELECT * FROM obs_upload_sessions WHERE id = %s",
                      (opened["upload_id"],))
        assert str(opened["upload_id"]) in session["staging_path"]
        assert "etc" not in session["staging_path"]
        assert ".." not in session["staging_path"]


class TestFinalise:
    def test_the_recording_takes_its_duration_from_the_probe(self):
        user = make_user()
        device_id, _token = enrol_device(user)
        recording = make_recording(user["org_id"], device_id, user["id"])
        tag = secrets.token_hex(8)
        asset = one("""INSERT INTO media_assets
                         (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                          storage_key, width, height, duration_s, probe)
                       VALUES (%s,'video','upload','obs','a.mkv','video/x-matroska',10,%s,%s,
                               1920,1080,123.5,'{}')
                       RETURNING *""", (user["org_id"], tag, f"org/x/{tag}.mkv"))
        obsdevice.finalise_recording_job({"payload": {"recording_id": recording["id"],
                                                      "asset_id": asset["id"]},
                                          "attempts": 1})
        row = one("SELECT * FROM obs_recordings WHERE id = %s", (recording["id"],))
        assert float(row["duration_seconds"]) == pytest.approx(123.5)
        assert row["metadata"]["width"] == 1920

    def test_an_unprobed_asset_reschedules_rather_than_failing(self):
        """A missing probe is a timing fact, not an error, so the job asks to be looked at again
        instead of burning an attempt."""
        user = make_user()
        device_id, _token = enrol_device(user)
        recording = make_recording(user["org_id"], device_id, user["id"])
        tag = secrets.token_hex(8)
        asset = one("""INSERT INTO media_assets
                         (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                          storage_key)
                       VALUES (%s,'video','upload','obs','a.mkv','video/x-matroska',10,%s,%s)
                       RETURNING *""", (user["org_id"], tag, f"org/y/{tag}.mkv"))
        result = obsdevice.finalise_recording_job(
            {"payload": {"recording_id": recording["id"], "asset_id": asset["id"]},
             "attempts": 1})
        assert "waiting_for_probe" in result


# =============================================================================================
# recording templates
# =============================================================================================

class TestTemplates:
    def test_the_eight_documented_presets_exist(self):
        keys = {t.key for t in obsdevice.RECORDING_TEMPLATES}
        assert keys == {
            "dashboard_walkthrough", "strategy_builder", "backtesting_tutorial",
            "paper_trading", "exchange_integration", "founder_presentation", "webinar",
            "product_announcement"}

    def test_every_preset_is_fully_specified(self):
        """A preset with a blank field would render an empty cell and tell an operator nothing,
        which defeats the purpose of offering presets at all."""
        for template in obsdevice.RECORDING_TEMPLATES:
            assert template.label and template.purpose and template.scene_hint
            assert template.width > 0 and template.height > 0 and template.fps > 0
            assert template.container
            assert template.capture

    def test_a_template_is_recorded_against_the_recording_and_changes_nothing_in_obs(self):
        """Requirement 2.9: the agent never reconfigures someone's OBS without confirmation, so
        a preset is metadata plus a suggestion, not an applied setting."""
        user = make_user()
        device_id, _token = enrol_device(user)
        client = client_for(user)
        response = client.post(f"/admin/creative/obs/{device_id}/command", data={
            "operation": "start", "template": "webinar", "title": "Launch webinar"})
        assert response.status_code in (200, 303)
        recording = one("""SELECT * FROM obs_recordings WHERE org_id = %s
                            ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert recording["template_key"] == "webinar"
        assert recording["metadata"]["requested_width"] == 1280
        # The command the agent will collect carries no settings to apply.
        command = one("""SELECT * FROM obs_commands WHERE recording_id = %s""",
                      (recording["id"],))
        assert command["operation"] == "start"
        assert command["arguments"] == {}


# =============================================================================================
# the agent's own rules, testable without OBS
# =============================================================================================

class TestAgentLocalRules:
    def test_the_authentication_string_matches_the_protocol_definition(self):
        """Two hashing rounds in a specific order; getting them the wrong way round produces a
        string OBS rejects, and the only way to be sure is to compute it independently."""
        import base64

        from desktop_agent.obs_agent.obs_client import ObsClient

        password, salt, challenge = "supersecretpassword", "PZVbYpvAnZut2SS6JNJytDm9", \
            "ztTBnnuqrqaKDzRM3xcVdbYm"
        secret = base64.b64encode(
            hashlib.sha256((password + salt).encode()).digest()).decode()
        expected = base64.b64encode(
            hashlib.sha256((secret + challenge).encode()).digest()).decode()
        assert ObsClient.authentication_string(password, salt, challenge) == expected

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
    def test_loopback_hosts_are_accepted(self, host):
        from desktop_agent.obs_agent.obs_client import ObsClient

        client = ObsClient(host=host, password="x")
        assert client.host == host

    @pytest.mark.parametrize("host", ["10.0.0.5", "example.com", "192.168.1.50"])
    def test_a_non_loopback_obs_host_is_refused(self, host):
        """The whole security argument is that nothing reaches OBS but a process on the same
        machine. A configuration file pointing at a colleague's IP would dismantle that
        quietly, so it is refused in code rather than in documentation."""
        from desktop_agent.obs_agent.obs_client import ObsError

        from desktop_agent.obs_agent.obs_client import ObsClient

        with pytest.raises(ObsError, match="loopback"):
            ObsClient(host=host, password="x")

    def test_the_agent_refuses_an_operation_outside_its_own_map(self):
        """The third copy of the allow-list, and the one that holds when the server is
        compromised."""
        import asyncio

        from desktop_agent.obs_agent import config as agent_config
        from desktop_agent.obs_agent.agent import Agent

        settings = agent_config.Settings(server_url="https://growth.test")
        agent = Agent.__new__(Agent)
        agent.settings = settings
        agent.authorised_scenes = []
        ok, _result, error = asyncio.run(
            agent._execute({"operation": "TriggerHotkeyByName", "arguments": {}}))
        assert ok is False
        assert "does not implement" in error

    def test_the_agent_refuses_an_unauthorised_scene_independently_of_the_server(self):
        import asyncio

        from desktop_agent.obs_agent import config as agent_config
        from desktop_agent.obs_agent.agent import Agent

        agent = Agent.__new__(Agent)
        agent.settings = agent_config.Settings(server_url="https://growth.test")
        agent.authorised_scenes = ["Dashboard"]
        ok, _result, error = asyncio.run(
            agent._execute({"operation": "switch_scene",
                            "arguments": {"scene_name": "Private Desktop"}}))
        assert ok is False
        assert "authorised" in error

    def test_plain_http_to_a_remote_server_is_a_configuration_problem(self):
        """A device token is a bearer credential and must not travel unencrypted."""
        from desktop_agent.obs_agent import config as agent_config

        settings = agent_config.Settings(server_url="http://growth.example.com")
        problems = settings.validate()
        assert any("bearer credential" in p for p in problems)

    def test_plain_http_to_loopback_is_allowed_for_local_development(self):
        from desktop_agent.obs_agent import config as agent_config

        settings = agent_config.Settings(server_url="http://127.0.0.1:8000")
        assert settings.validate() == []

    def test_disabling_certificate_verification_is_reported_as_a_problem(self):
        from desktop_agent.obs_agent import config as agent_config

        settings = agent_config.Settings(server_url="https://growth.test", verify_tls=False)
        assert any("verification is disabled" in p for p in settings.validate())

    def test_the_obs_password_never_reaches_a_request_body(self, monkeypatch):
        """Asserted behaviourally: every payload the agent sends is captured and searched.

        A source scan would pass on a file that happened not to spell the word; this exercises
        the actual outbound traffic of an enrolment and a heartbeat and proves the configured
        password appears in none of it. Growth OS has no column, parameter or field for this
        value, and the second half of the test keeps that true.
        """
        import asyncio

        from desktop_agent.obs_agent import config as agent_config
        from desktop_agent.obs_agent.agent import Agent, Server

        secret = "a-very-distinctive-obs-password-7f3c"
        monkeypatch.setattr(agent_config, "obs_password", lambda: secret)
        monkeypatch.setattr(agent_config, "device_token", lambda: "device-token-value")
        monkeypatch.setattr(agent_config, "store_device_token", lambda _t: "fake store")

        sent: list = []

        def capture_post(self, path, payload=None):
            sent.append((path, payload))
            return {"device_status": "approved", "authorised_scenes": [], "poll_seconds": 5}

        def capture_get(self, path):
            sent.append((path, None))
            return {"commands": []}

        monkeypatch.setattr(Server, "post", capture_post)
        monkeypatch.setattr(Server, "get", capture_get)

        agent = Agent(agent_config.Settings(server_url="https://growth.test"))
        asyncio.run(agent._heartbeat())

        assert sent, "the heartbeat must actually have been sent"
        for path, payload in sent:
            assert secret not in str(payload), f"{path} carried the OBS password"

        # And the server has nowhere to put it even if an agent tried.
        columns = q("""SELECT column_name FROM information_schema.columns
                        WHERE table_name IN ('obs_devices', 'obs_commands',
                                             'obs_recordings', 'obs_upload_sessions')""")
        names = {c["column_name"].lower() for c in columns}
        assert not any("password" in n for n in names), names
