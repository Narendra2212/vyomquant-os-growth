"""Definitions, ownership, lifecycle, limits and recovery."""
from __future__ import annotations

from agentkit import (SEARCH, clean, drain, finish, mock, one, q, result, schema, state,  # noqa: F401
                       submit, user)

import json

import psycopg
import pytest

from growth_api.app.agents import (config, definitions, dispatcher, lifecycle, orchestrator, registry,
                                   runtime, task_instances, workflows)
from growth_api.app.agents.providers import ProviderError


# ---------------------------------------------------------------- definitions

def test_exactly_52_valid_definitions_seed_once():
    assert definitions.problems() == []
    assert len({a.key for a in definitions.AGENTS}) == 52
    assert len({a.department for a in definitions.AGENTS}) == 15
    assert one("SELECT count(*) AS n FROM agent_definitions WHERE org_id = 1")["n"] == 52
    assert registry.seed(1) == {"added": 0, "updated": 0, "unchanged": 52}
    assert one("SELECT count(*) AS n FROM agent_definition_versions")["n"] == 52


def test_every_definition_is_specific():
    prompts = [a.prompt() for a in definitions.AGENTS]
    assert len(set(prompts)) == 52 and min(map(len, prompts)) > 400
    assert all(a.mission and a.success and a.escalation and a.context for a in definitions.AGENTS)


def test_a_founders_change_survives_a_deploy():
    owner = user()
    row = registry.update(1, "product_manager", owner, {"limits": {"usd": 0.1}, "note": "cheaper"})
    assert row["version"] == 2 and row["customised"]
    q("UPDATE agent_definitions SET seed_hash = 'older' WHERE agent_key IN "
      "('product_manager', 'chief_of_staff')")
    assert registry.seed(1)["updated"] == 1               # only the one nobody touched
    kept = registry.get(1, "product_manager")
    assert kept["config"]["limits"]["usd"] == 0.1 and registry.newer_shipped(kept)
    assert one("""SELECT created_by FROM agent_definition_versions v JOIN agent_definitions d
                  ON d.id = v.definition_id WHERE agent_key = 'product_manager'
                  AND v.version = 2""")["created_by"] == owner["id"]


@pytest.mark.parametrize("changes", [
    {"tools": ["company.submit_result", "company.request_human", "shell.run"]},
    {"tools": ["knowledge.search"]}, {"autonomy": 4}, {"sudo": True}])
def test_invalid_definition_changes_are_refused(changes):
    with pytest.raises(registry.RegistryError):
        registry.update(1, "product_manager", user(), changes)


def test_trading_agents_can_never_be_given_writes():
    for changes in ({"autonomy": 2}, {"tools": ["company.submit_result", "company.request_human",
                                                "github.create_issue"]}):
        with pytest.raises(registry.RegistryError):
            registry.update(1, "trading_risk_monitor", user(), changes)


# ---------------------------------------------------------------- ownership

def test_one_task_gets_one_instance_and_history():
    task = submit()
    rows = q("SELECT * FROM agent_instances WHERE task_id = %s", (task["task_id"],))
    assert len(rows) == 1 and rows[0]["is_current"] and rows[0]["agent_key"] == "chief_of_staff"
    assert one("SELECT count(*) AS n FROM agent_assignments")["n"] == 1
    states = [r["to_state"] for r in q("SELECT to_state FROM agent_events WHERE kind = 'state' "
                                       "AND task_id = %s ORDER BY id", (task["task_id"],))]
    assert states[:4] == ["created", "classified", "assigned", "queued"]


def test_the_database_refuses_a_second_owner_or_live_run():
    task = submit()
    row = one("SELECT * FROM agent_instances")
    with pytest.raises(psycopg.errors.UniqueViolation):
        q("""INSERT INTO agent_instances (task_id, definition_id, definition_version, agent_key,
             assignment_reason) VALUES (%s,%s,1,'chief_of_staff','x')""",
          (task["task_id"], row["definition_id"]))
    with pytest.raises(psycopg.errors.UniqueViolation):
        q("INSERT INTO agent_runs (task_id, instance_id, attempt) VALUES (%s,%s,9)",
          (task["task_id"], row["id"]))


def test_two_tasks_for_one_role_get_two_instances():
    a, b = submit("Prepare the Monday agenda."), submit("Prepare the Friday agenda.")
    keys = {r["instance_key"] for r in q("SELECT instance_key FROM agent_instances")}
    assert a["task_id"] != b["task_id"] and len(keys) == 2


@pytest.mark.parametrize("text,owner", [
    ("There is an SQL injection vulnerability in the login page", "application_security_analyst"),
    ("Reconcile the missing payment from Tuesday", "payment_reconciliation_agent"),
    ("zzz qqq", "task_intake_router")])
def test_routing(text, owner):
    choice = dispatcher.choose(1, text=text)
    assert choice.agent_key == owner and choice.reason


def test_an_unknown_type_or_paused_agent_falls_back_to_the_router():
    assert dispatcher.choose(1, text="x", task_type="no_such").agent_key == "task_intake_router"
    registry.update(1, "product_manager", user(), {"status": "paused"})
    assert dispatcher.choose(1, text="x", task_type="feature_request").agent_key == \
        "task_intake_router"
    with pytest.raises(registry.RegistryError):
        registry.update(1, "task_intake_router", user("admin"), {"status": "paused"})


def test_replaying_a_request_makes_no_second_task():
    owner = user()
    first = submit(by=owner)
    assert submit(by=owner)["task_id"] == first["task_id"]
    a = submit("Something else entirely", by=owner, idempotency_key="k1")
    b = submit("Worded differently", by=owner, idempotency_key="k1")
    assert a["task_id"] == b["task_id"]


def test_reassigning_keeps_history():
    owner = user()
    task = submit(by=owner)
    task_instances.reassign(1, task["task_id"], "product_manager", user=owner, reason="Product work")
    rows = q("SELECT agent_key, is_current, status FROM agent_instances ORDER BY id")
    assert [(r["agent_key"], r["is_current"]) for r in rows] == [
        ("chief_of_staff", False), ("product_manager", True)]
    last = one("SELECT * FROM agent_assignments ORDER BY id DESC LIMIT 1")
    assert last["reason"] == "Product work" and last["actor_id"] == owner["id"]
    assert last["from_instance_id"]
    with pytest.raises(task_instances.TaskError):
        task_instances.reassign(1, task["task_id"], "product_manager", user=owner, reason="again")


# ---------------------------------------------------------------- a run

def test_a_task_runs_to_a_verified_result():
    mock.script(finish(None), finish(None))
    task = submit()
    drain()
    done = lifecycle.get(task["task_id"])
    assert done["state"] == "completed" and done["verification"]["verdict"] == "pass"
    board = one("SELECT status, progress_pct FROM tasks WHERE id = %s", (task["task_id"],))
    assert board == {"status": "approved", "progress_pct": 100}
    run = one("SELECT * FROM agent_runs")
    assert run["status"] == "succeeded" and run["checkpoint"] is None and run["steps"] == 2
    assert one("SELECT count(*) AS n FROM agent_provider_usage WHERE cost_basis = 'mock'")["n"] == 2


def test_nothing_runs_while_execution_is_off(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTION_ENABLED", "false")
    task = submit()
    drain()
    assert state(task["task_id"]) == "queued" and not mock.requests
    monkeypatch.setenv("AGENT_RUNTIME_ENABLED", "false")
    with pytest.raises(orchestrator.RuntimeDisabled):
        submit("Another")


def test_safe_defaults(monkeypatch):
    for name in [*config.FLAGS, *config.INTS, *config.MONEY]:
        monkeypatch.delenv(name, raising=False)
    assert not config.runtime_enabled() and not config.execution_enabled()
    assert config.flag("AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS")
    assert not any(config.flag(f) for f in config.FLAGS
                   if f != "AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS")
    monkeypatch.setenv("AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS", "nope")
    monkeypatch.setenv("AGENT_MAX_CHILD_DEPTH", "99")
    assert config.flag("AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS")
    assert config.integer("AGENT_MAX_CHILD_DEPTH") == 6 and len(config.problems()) == 2


def test_a_claim_without_a_real_tool_call_is_not_accepted():
    """The same false result three times: two corrections, then a person."""
    lie = result(["Overdue and waiting items are listed with owners"], tool="metrics__company")
    mock.script(lie, lie, lie)
    task = submit()
    drain()
    done = lifecycle.get(task["task_id"])
    assert done["state"] == "needs_human" and "really happened" in done["state_reason"]
    assert [r["verdict"] for r in q("SELECT verdict FROM agent_evaluations")] == ["fail"] * 3
    assert "was not accepted" in mock.requests[1].messages[-1]["results"][0]["content"]


def test_an_unmet_criterion_cannot_be_called_complete():
    name, args = result(["Overdue and waiting items are listed with owners"])
    args["criteria"][0]["met"] = False
    mock.script(SEARCH, (name, args), (name, {**args, "status": "partial"}))
    task = submit()
    drain()
    assert state(task["task_id"]) == "partially_completed"


def test_transitions_outside_the_table_are_refused():
    task = submit()
    for target in ("completed", "executing", "verifying"):
        with pytest.raises(lifecycle.InvalidTransition):
            lifecycle.move(task["task_id"], target)
    for target in ("planning", "executing", "verifying"):
        lifecycle.move(task["task_id"], target)
    with pytest.raises(lifecycle.InvalidTransition, match="passing verification"):
        lifecycle.move(task["task_id"], "completed")
    assert "completed" not in lifecycle.ALLOWED["executing"]
    assert all("completed" not in lifecycle.ALLOWED[s] for s in lifecycle.ALLOWED if s != "verifying")


def test_a_provider_failure_is_retried_as_a_new_linked_attempt():
    mock.script(ProviderError("timeout", "Too slow."), finish(None), finish(None))
    task = submit()
    drain()
    waiting = lifecycle.get(task["task_id"])
    assert waiting["state"] == "retry_wait" and waiting["retry_at"]
    q("UPDATE agent_tasks SET retry_at = now() - interval '1 second'")
    orchestrator.sweep()
    drain()
    runs = q("SELECT * FROM agent_runs ORDER BY attempt")
    assert [r["status"] for r in runs] == ["failed", "succeeded"]
    assert runs[1]["previous_run_id"] == runs[0]["id"] and runs[0]["error_code"] == "timeout"
    assert runs[0]["instance_id"] == runs[1]["instance_id"]
    assert state(task["task_id"]) == "completed"


def test_attempts_are_bounded():
    mock.script(*[ProviderError("timeout", "Too slow.")] * 5)
    task = submit()
    for _ in range(5):
        drain()
        q("UPDATE agent_tasks SET retry_at = now() - interval '1 second' WHERE state = 'retry_wait'")
        orchestrator.sweep()
    assert state(task["task_id"]) == "failed"
    assert one("SELECT count(*) AS n FROM agent_runs")["n"] == 3


def test_a_person_can_retry_with_a_note():
    owner = user()
    mock.script(("company__request_human", {"question": "Which week?", "why": "It is not stated."}))
    task = submit(by=owner)
    drain()
    assert state(task["task_id"]) == "needs_human"
    mock.script(finish(None), finish(None))
    task_instances.retry(1, task["task_id"], user=owner, note="The week of 4 January.")
    orchestrator.dispatch(1)
    drain()
    assert state(task["task_id"]) == "completed"
    assert "The week of 4 January." in mock.requests[-1].messages[0]["text"]


def test_step_and_budget_limits_hand_over_to_a_person():
    owner = user()
    registry.update(1, "chief_of_staff", owner, {"limits": {"steps": 2}})
    mock.script(*[SEARCH] * 5)
    task = submit(by=owner)
    drain()
    assert lifecycle.get(task["task_id"])["state_reason"].startswith("The step limit")
    registry.update(1, "chief_of_staff", owner, {"limits": {"steps": 9, "usd": 0.001}})
    other = submit("Prepare another agenda.", by=owner)
    drain()
    row = lifecycle.get(other["task_id"])
    assert row["state"] == "needs_human" and "budget" in row["state_reason"]


def test_a_lost_worker_resumes_without_repeating_model_turns():
    mock.script(finish(None), finish(None))
    task = submit()
    run = one("SELECT id FROM agent_runs")
    first = runtime._Worker.turn

    def crash_after_one(self):
        if self.run["steps"] == 1:
            raise KeyboardInterrupt
        first(self)

    runtime._Worker.turn = crash_after_one
    try:
        with pytest.raises(KeyboardInterrupt):
            runtime.execute(run["id"])
    finally:
        runtime._Worker.turn = first
    assert runtime.execute(run["id"]) == {"skipped": "not waiting to run"}     # lease still held
    q("UPDATE agent_runs SET lease_until = now() - interval '1 second'")
    assert runtime.recover_leases() == 1
    drain()
    assert state(task["task_id"]) == "completed"
    assert one("SELECT steps FROM agent_runs")["steps"] == 2 and len(mock.requests) == 2


def test_kill_switches_hold_work_and_release_it():
    from growth_api.app.agents import policy_engine
    owner = user()
    for scope, target in (("all", "*"), ("department", "executive"), ("agent", "chief_of_staff")):
        policy_engine.set_switch(1, scope, target, True, user=owner, reason="drill")
        task = submit(f"Prepare the agenda for {scope}.", by=owner)
        drain()
        assert state(task["task_id"]) == "queued"
        policy_engine.set_switch(1, scope, target, False, user=owner, reason="over")
        mock.script(finish(None), finish(None))
        orchestrator.sweep()
        drain()
        assert state(task["task_id"]) == "completed"


def test_cancelling_on_the_task_board_cancels_the_agent(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTION_ENABLED", "false")
    task = submit()
    q("UPDATE tasks SET status = 'revoked' WHERE id = %s", (task["task_id"],))
    orchestrator.sweep()
    assert state(task["task_id"]) == "cancelled"


def test_a_missed_deadline_expires(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTION_ENABLED", "false")
    task = submit()
    q("UPDATE agent_tasks SET deadline_at = now() - interval '1 minute'")
    orchestrator.sweep()
    assert state(task["task_id"]) == "expired"


# ---------------------------------------------------------------- delegation

def plan(*keys, agent="product_manager", **after):
    return ("company__create_child_tasks", {"tasks": [
        {"key": k, "agent_key": agent, "title": f"Child task {k}",
         "objective": f"Find out the answer to part {k} of the goal.",
         "acceptance": ["The part is answered"], "depends_on": after.get(k, [])} for k in keys]})


def test_children_have_their_own_instances_and_the_parent_reads_their_results():
    answered = {"done": False}

    def parent_or_child(req):
        if "Child task" in req.messages[0]["text"]:
            return finish(None)(req)
        if len(req.messages) == 1:
            return plan("a", "b", b=["a"])
        kids = json.loads(req.messages[2]["results"][0]["content"].split("\n")[1])
        assert [k["state"] for k in kids] == ["completed", "completed"]
        answered["done"] = True
        return result(list(definitions.BY_KEY["ceo_orchestrator"].success), evidence=[
            {"claim": "Part done", "kind": "child_task", "reference": f"task:{k['task_id']}"}
            for k in kids])

    mock.script(*[parent_or_child] * 6)
    task = submit("Get ready for the launch", agent="ceo_orchestrator")
    drain()
    assert answered["done"] and state(task["task_id"]) == "completed"
    assert one("SELECT count(*) AS n FROM agent_instances")["n"] == 3
    assert one("SELECT count(DISTINCT instance_key) AS n FROM agent_instances")["n"] == 3
    kids = orchestrator.children(task["task_id"])
    assert all(one("SELECT depth, root_task_id FROM agent_tasks WHERE task_id = %s", (k["task_id"],))
               == {"depth": 1, "root_task_id": task["task_id"]} for k in kids)


@pytest.mark.parametrize("bad,words", [
    (plan("a", "b", a=["b"], b=["a"]), "circle"), (plan("a", a=["zz"]), "not in the plan"),
    (plan("a", agent="nobody_here"), "not an active agent"), (plan("a", "a"), "share a key"),
    (plan(*[f"k{n}" for n in range(9)]), "at most 8"),
    (plan("a", agent="ceo_orchestrator"), "your own part")])
def test_bad_plans_create_nothing(bad, words):
    mock.script(bad, ("company__request_human", {"question": "What now?", "why": "The plan failed."}))
    task = submit("Get ready for the launch", agent="ceo_orchestrator")
    drain()
    assert words in mock.requests[1].messages[-1]["results"][0]["content"]
    assert orchestrator.children(task["task_id"]) == []


def test_depth_is_limited(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_CHILD_DEPTH", "0")
    mock.script(plan("a"), ("company__request_human", {"question": "What now?", "why": "Too deep."}))
    submit("Get ready for the launch", agent="ceo_orchestrator")
    drain()
    assert "nested too deeply" in mock.requests[1].messages[-1]["results"][0]["content"]


def test_a_parent_cannot_call_failed_children_complete():
    def turn(req):
        if "Child task" in req.messages[0]["text"]:
            raise ProviderError("bad_request", "Refused.")
        if len(req.messages) == 1:
            return plan("a")
        return result(list(definitions.BY_KEY["ceo_orchestrator"].success), evidence=[
            {"claim": "Part done", "kind": "child_task",
             "reference": f"task:{one('SELECT max(task_id) AS m FROM agent_tasks')['m']}"}])
    mock.script(*[turn] * 6)
    task = submit("Get ready for the launch", agent="ceo_orchestrator")
    drain()
    row = lifecycle.get(task["task_id"])
    assert row["state"] == "needs_human" and "failed child" in row["state_reason"]


def test_cancelling_a_parent_cancels_open_children(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTION_ENABLED", "false")
    owner = user()
    run, _ = workflows.start(1, "seo_audit", user=owner)
    assert len(task_instances.cancel(1, run["root_task_id"], user=owner, reason="Not now")) == 3
    orchestrator.handle_events()
    assert one("SELECT status FROM agent_workflow_runs")["status"] == "cancelled"
