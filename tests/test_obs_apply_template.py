"""Applying a recording preset to a workstation's OBS: the one setting Growth OS may change.

THE RULE THIS SITS INSIDE. Requirement 2.9 says Growth OS must not change somebody's OBS without
explicit confirmation, and until now the command vocabulary honoured that by containing nothing
that could change a setting at all: start, stop, pause, resume, switch to an authorised scene.
That was the right default and it left the eight recording presets as text on a page -- an
operator read "1080p30" and set it themselves, or did not.

`apply_template` is the exception, and these tests are mostly about the four things that keep it
an exception rather than a hole:

  * **No values cross the boundary.** The request carries a preset *key*; the geometry is
    resolved server-side from `RECORDING_TEMPLATES`. There is no request shape that sets an
    arbitrary canvas, which is `test_a_geometry_cannot_be_submitted`.
  * **A typed confirmation and `admin`.** Not a checkbox: a checkbox is one click from an
    accident and this reconfigures someone else's computer.
  * **The agent checks again.** It bounds the numbers itself and refuses while recording,
    because a compromised server must not be able to set a canvas to 16 by 9 pixels or to
    something OBS cannot allocate.
  * **It is reversible.** The result carries the previous settings, so undoing it needs the
    command history rather than somebody's memory.

What is deliberately *not* applied: the container and the audio-device choices. Those live in the
operator's own output profile under machine-specific names, and guessing one wrong means silently
recording no sound.
"""

import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")
os.environ.setdefault("GROWTH_SECRET", "test-secret-test-secret-test-secret")

import psycopg  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, main, migrate, obsdevice  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


def make_org():
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"Tpl org {tag}", f"tplorg-{tag}"))["id"]


def make_user(role="admin", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"tpl-{tag}@x.test", f"Tpl {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def make_device(org_id, status="approved"):
    return one("""INSERT INTO obs_devices (org_id, device_name, device_status)
                  VALUES (%s,%s,%s) RETURNING *""",
               (org_id, f"ws-{secrets.token_hex(3)}", status))


def a_preset():
    return next(iter(obsdevice.TEMPLATES_BY_KEY.values()))


# ---------------------------------------------------------------------------------------------
# the vocabulary
# ---------------------------------------------------------------------------------------------

class TestVocabulary:

    def test_the_operation_is_allowed_in_all_three_places(self):
        """The server list, the database CHECK and the agent's own copy. Two copies of one small
        list is the design; a value added in one place and not the others is an insert that
        fails or a command the agent refuses, which is the correct failure both ways."""
        assert "apply_template" in obsdevice.ALLOWED_OPERATIONS
        device = make_device(make_org())
        # The CHECK: this insert would fail if 025 had not widened it.
        q("""INSERT INTO obs_commands
               (org_id, device_id, operation, arguments, expires_at)
             VALUES (%s,%s,'apply_template','{}'::jsonb, now() + interval '1 hour')""",
          (device["org_id"], device["id"]))

        from desktop_agent.obs_agent import agent as agent_module
        assert "apply_template" in agent_module.OPERATIONS

    def test_it_counts_as_a_mutating_operation(self):
        """So it requires a raised role and writes an audit row, rather than being logged like a
        status read."""
        assert "apply_template" in obsdevice.MUTATING_OPERATIONS

    def test_it_is_described_for_the_dashboard(self):
        help_text = obsdevice.OPERATION_HELP["apply_template"]
        assert "confirmation" in help_text
        assert "previous" in help_text

    def test_an_unknown_operation_is_still_refused_by_the_database(self):
        """The widening added one value and did not open the column."""
        device = make_device(make_org())
        with pytest.raises(psycopg.errors.CheckViolation):
            q("""INSERT INTO obs_commands
                   (org_id, device_id, operation, arguments, expires_at)
                 VALUES (%s,%s,'SetStreamServiceSettings','{}'::jsonb,
                         now() + interval '1 hour')""",
              (device["org_id"], device["id"]))


# ---------------------------------------------------------------------------------------------
# what crosses the boundary
# ---------------------------------------------------------------------------------------------

class TestArguments:

    def test_the_geometry_is_resolved_from_the_preset(self):
        user = make_user()
        device = make_device(user["org_id"])
        preset = a_preset()
        command = obsdevice.enqueue_command(
            device["id"], user["org_id"], "apply_template",
            arguments={"template": preset.key}, actor_id=user["id"])
        stored = one("SELECT * FROM obs_commands WHERE id = %s", (command["id"],))
        assert stored["arguments"]["template"] == preset.key
        assert stored["arguments"]["width"] == preset.width
        assert stored["arguments"]["height"] == preset.height
        assert stored["arguments"]["fps"] == preset.fps

    def test_a_geometry_cannot_be_submitted(self):
        """The assertion this feature's safety rests on. An operator -- or a bug, or a
        compromised caller -- may choose a preset and may not choose a canvas size."""
        user = make_user()
        device = make_device(user["org_id"])
        preset = a_preset()
        command = obsdevice.enqueue_command(
            device["id"], user["org_id"], "apply_template",
            arguments={"template": preset.key, "width": 9999, "height": 8,
                       "fps": 1000, "extra": "payload"},
            actor_id=user["id"])
        stored = one("SELECT * FROM obs_commands WHERE id = %s", (command["id"],))
        assert stored["arguments"]["width"] == preset.width
        assert stored["arguments"]["fps"] == preset.fps
        assert "extra" not in stored["arguments"]

    def test_an_unknown_preset_is_refused(self):
        user = make_user()
        device = make_device(user["org_id"])
        with pytest.raises(HTTPException) as exc:
            obsdevice.enqueue_command(device["id"], user["org_id"], "apply_template",
                                      arguments={"template": "4k-cinema"},
                                      actor_id=user["id"])
        assert exc.value.status_code == 400
        assert "not a recording preset" in str(exc.value.detail)

    def test_no_preset_at_all_is_refused(self):
        user = make_user()
        device = make_device(user["org_id"])
        with pytest.raises(HTTPException):
            obsdevice.enqueue_command(device["id"], user["org_id"], "apply_template",
                                      arguments={}, actor_id=user["id"])

    def test_a_pending_device_is_refused(self):
        """Same rule as every other command: a device awaiting approval receives nothing."""
        user = make_user()
        device = make_device(user["org_id"], status="pending")
        with pytest.raises(HTTPException):
            obsdevice.enqueue_command(device["id"], user["org_id"], "apply_template",
                                      arguments={"template": a_preset().key},
                                      actor_id=user["id"])


# ---------------------------------------------------------------------------------------------
# the confirmation
# ---------------------------------------------------------------------------------------------

class TestConfirmation:

    def _post(self, user, device, **data):
        payload = {"template": a_preset().key}
        payload.update(data)
        return client_for(user).post(
            f"/admin/creative/obs/{device['id']}/apply-template", data=payload,
            follow_redirects=False)

    def test_the_right_phrase_queues_the_command(self):
        user = make_user("admin")
        device = make_device(user["org_id"])
        response = self._post(user, device,
                              confirm=obsdevice.APPLY_TEMPLATE_CONFIRMATION)
        assert response.status_code == 303
        assert "error=" not in response.headers["location"]
        assert one("""SELECT * FROM obs_commands WHERE device_id = %s
                       AND operation = 'apply_template'""", (device["id"],)) is not None

    def test_no_confirmation_sends_nothing(self):
        user = make_user("admin")
        device = make_device(user["org_id"])
        response = self._post(user, device)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        assert one("""SELECT * FROM obs_commands WHERE device_id = %s
                       AND operation = 'apply_template'""", (device["id"],)) is None

    def test_a_near_miss_phrase_sends_nothing(self):
        """Compared exactly, because "close enough" on a confirmation is not a confirmation."""
        user = make_user("admin")
        device = make_device(user["org_id"])
        response = self._post(user, device, confirm="change obs")
        assert "error=" in response.headers["location"]
        assert one("""SELECT * FROM obs_commands WHERE device_id = %s
                       AND operation = 'apply_template'""", (device["id"],)) is None

    def test_an_editor_cannot_apply_a_preset(self):
        """`admin`, because this changes a setting on somebody else's computer. An editor can
        start and stop recordings all day and still not reconfigure the workstation."""
        user = make_user("editor")
        device = make_device(user["org_id"])
        response = self._post(user, device,
                              confirm=obsdevice.APPLY_TEMPLATE_CONFIRMATION)
        assert response.status_code == 403

    def test_the_editor_command_form_refuses_this_operation(self):
        """The operation arrives in a form field, so "the UI does not offer it" is not an
        authorisation control. The editor route refuses it explicitly."""
        user = make_user("editor")
        device = make_device(user["org_id"])
        response = client_for(user).post(
            f"/admin/creative/obs/{device['id']}/command",
            data={"operation": "apply_template", "template": a_preset().key},
            follow_redirects=False)
        assert response.status_code == 400
        assert one("""SELECT * FROM obs_commands WHERE device_id = %s
                       AND operation = 'apply_template'""", (device["id"],)) is None

    def test_another_orgs_device_is_a_404(self):
        mine = make_user("admin")
        theirs = make_user("admin")
        device = make_device(theirs["org_id"])
        response = self._post(mine, device,
                              confirm=obsdevice.APPLY_TEMPLATE_CONFIRMATION)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        assert one("""SELECT * FROM obs_commands WHERE device_id = %s
                       AND operation = 'apply_template'""", (device["id"],)) is None

    def test_the_action_is_audited(self):
        user = make_user("admin")
        device = make_device(user["org_id"])
        self._post(user, device, confirm=obsdevice.APPLY_TEMPLATE_CONFIRMATION)
        row = one("""SELECT * FROM audit_log WHERE user_id = %s
                      ORDER BY id DESC LIMIT 1""", (user["id"],))
        assert row is not None
        assert "apply_template" in (row["action"] + row["target"] + row["detail"])

    def test_the_page_says_what_is_not_applied(self):
        """An operator who believes the preset set their audio would record silence and not know
        why until the file was reviewed."""
        user = make_user("admin")
        make_device(user["org_id"])
        raw = client_for(user).get("/admin/creative/obs").text
        page = " ".join(raw.split())
        assert obsdevice.APPLY_TEMPLATE_CONFIRMATION in page
        assert "never applied" in page
        assert "recording no sound" in page


# ---------------------------------------------------------------------------------------------
# the agent's own checks
# ---------------------------------------------------------------------------------------------

class FakeObs:
    """Enough of the obs-websocket client to drive the handler, recording every request."""

    def __init__(self, *, recording=False, settings=None):
        self.calls: list[tuple[str, dict]] = []
        self._recording = recording
        self._settings = settings or {"baseWidth": 1280, "baseHeight": 720,
                                      "outputWidth": 1280, "outputHeight": 720,
                                      "fpsNumerator": 25, "fpsDenominator": 1}

    async def request(self, request_type: str, data: dict | None = None) -> dict:
        self.calls.append((request_type, dict(data or {})))
        if request_type == "GetRecordStatus":
            return {"outputActive": self._recording}
        if request_type == "GetVideoSettings":
            return dict(self._settings)
        if request_type == "SetVideoSettings":
            self._settings = {"baseWidth": data["baseWidth"], "baseHeight": data["baseHeight"],
                              "outputWidth": data["outputWidth"],
                              "outputHeight": data["outputHeight"],
                              "fpsNumerator": data["fpsNumerator"],
                              "fpsDenominator": data["fpsDenominator"]}
            return {}
        return {}


def build_agent(obs):
    from desktop_agent.obs_agent import agent as agent_module

    instance = object.__new__(agent_module.Agent)
    instance.obs = obs

    async def ensure():
        return None

    instance._ensure_obs = ensure
    return instance, agent_module


def run(coro):
    import asyncio
    return asyncio.run(coro)


class TestAgentSide:

    def test_it_sets_the_canvas_and_the_frame_rate(self):
        obs = FakeObs()
        instance, _ = build_agent(obs)
        result = run(instance._op_apply_template(
            {"template": "x", "width": 1920, "height": 1080, "fps": 30}))
        # The *data* of the SetVideoSettings call. `dict(calls)` was the first attempt and keys
        # by request name, so the lookups below were asking the wrong dictionary.
        sent = next(data for name, data in obs.calls if name == "SetVideoSettings")
        assert sent["baseWidth"] == 1920
        assert sent["baseHeight"] == 1080
        assert sent["outputWidth"] == 1920
        assert sent["fpsNumerator"] == 30
        assert sent["fpsDenominator"] == 1
        assert result["applied"] == {"width": 1920, "height": 1080, "fps": 30}

    def test_it_reports_the_previous_settings(self):
        """What makes the change reversible from the command history rather than from memory."""
        obs = FakeObs()
        instance, _ = build_agent(obs)
        result = run(instance._op_apply_template(
            {"template": "x", "width": 1920, "height": 1080, "fps": 30}))
        assert result["previous"]["base_width"] == 1280
        assert result["previous"]["fps_numerator"] == 25

    def test_it_reads_the_previous_settings_before_writing(self):
        """So a failure halfway still leaves a record of what to go back to."""
        obs = FakeObs()
        instance, _ = build_agent(obs)
        run(instance._op_apply_template(
            {"template": "x", "width": 1920, "height": 1080, "fps": 30}))
        names = [c[0] for c in obs.calls]
        assert names.index("GetVideoSettings") < names.index("SetVideoSettings")

    def test_it_refuses_while_recording(self):
        """Changing the canvas mid-recording writes a file that is half one size and half
        another."""
        from desktop_agent.obs_agent.agent import AgentError
        obs = FakeObs(recording=True)
        instance, _ = build_agent(obs)
        with pytest.raises(AgentError) as exc:
            run(instance._op_apply_template(
                {"template": "x", "width": 1920, "height": 1080, "fps": 30}))
        assert "recording" in str(exc.value)
        assert not any(c[0] == "SetVideoSettings" for c in obs.calls)

    @pytest.mark.parametrize("width,height", [(16, 9), (320, 240), (99999, 1080),
                                              (1920, 100000)])
    def test_it_bounds_the_geometry_independently(self, width, height):
        """The agent's own check, not a duplicate of the server's for its own sake: a
        compromised server must not be able to leave a workstation with a canvas its owner has
        to repair by hand."""
        from desktop_agent.obs_agent.agent import AgentError
        obs = FakeObs()
        instance, _ = build_agent(obs)
        with pytest.raises(AgentError):
            run(instance._op_apply_template(
                {"template": "x", "width": width, "height": height, "fps": 30}))
        assert not any(c[0] == "SetVideoSettings" for c in obs.calls)

    @pytest.mark.parametrize("fps", [0, 1, 23, 120, 1000])
    def test_it_bounds_the_frame_rate_independently(self, fps):
        from desktop_agent.obs_agent.agent import AgentError
        obs = FakeObs()
        instance, _ = build_agent(obs)
        with pytest.raises(AgentError):
            run(instance._op_apply_template(
                {"template": "x", "width": 1920, "height": 1080, "fps": fps}))

    def test_every_shipped_preset_passes_the_agents_bounds(self):
        """The two lists have to agree or a preset an operator can choose is one the agent
        refuses, which would read as a broken feature rather than a safety limit."""
        from desktop_agent.obs_agent import agent as agent_module
        for preset in obsdevice.TEMPLATES_BY_KEY.values():
            assert agent_module.MIN_CAPTURE_DIMENSION <= preset.width \
                <= agent_module.MAX_CAPTURE_DIMENSION, preset.key
            assert agent_module.MIN_CAPTURE_DIMENSION <= preset.height \
                <= agent_module.MAX_CAPTURE_DIMENSION, preset.key
            assert preset.fps in agent_module.ALLOWED_FPS, preset.key

    def test_it_does_not_touch_the_container_or_the_audio_devices(self):
        """The limit that keeps this inside requirement 2.9: nothing here writes an output
        setting, an input or a profile parameter."""
        obs = FakeObs()
        instance, _ = build_agent(obs)
        result = run(instance._op_apply_template(
            {"template": "x", "width": 1920, "height": 1080, "fps": 30,
             "container": "mkv"}))
        for name, _data in obs.calls:
            assert name in ("GetRecordStatus", "GetVideoSettings", "SetVideoSettings"), name
        assert "not_applied" in result
        assert "no sound" in result["not_applied"]["reason"]
