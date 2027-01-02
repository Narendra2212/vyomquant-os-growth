"""The AI Company OS: specialist agents on one shared runtime.

Layers, each importing only those above it:

  config, schemas, privacy          settings, JSON-schema validation, classification and redaction
  definitions, registry             the 52 roles, seeded and versioned
  lifecycle, task_instances         one task, one primary instance, audited transitions
  dispatcher, orchestrator          routing and validated decomposition
  providers/, model_router, cost_manager
  policy_engine, tool_registry, tool_executor, approvals, tools/
  memory, evaluator, runtime, worker
  workflows/, api/

Nothing here runs a model or a tool unless AGENT_RUNTIME_ENABLED and AGENT_EXECUTION_ENABLED are
both true. See docs/ai-company-os/ARCHITECTURE.md.
"""
