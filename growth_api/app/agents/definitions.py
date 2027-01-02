"""The 52 agent definitions shipped with the code.

Data only. The registry copies these into `agent_definitions` once per organisation and refreshes a
row only while nobody has customised it. A role's instructions are in
`prompts/<department>/<agent_key>.md`; rules every agent shares are in `prompts/shared.md`.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

PROMPTS = Path(__file__).parent / "prompts"

DEPARTMENTS: dict[str, str] = {
    "executive": "Executive Office", "product": "Product", "engineering": "Engineering",
    "qa": "Quality Assurance", "devops": "DevOps and Reliability",
    "security": "Security, Privacy and Compliance", "trading_operations": "Trading Operations",
    "support": "Customer Support", "customer_success": "Customer Success", "sales": "Sales",
    "marketing": "Marketing", "finance": "Finance", "legal": "Legal", "hr": "People",
    "data": "Data and Business Intelligence",
}
ROUTER = "task_intake_router"
REVIEWERS = {"engineering": "independent_code_reviewer", "qa": "independent_code_reviewer"}
DEFAULT_REVIEWER = "compliance_monitor"

#: Every agent can finish, ask, read its own task's context, write notes and documents, and search.
BASE_TOOLS = ("company.submit_result", "company.request_human", "company.read_task",
              "company.add_note", "company.save_document", "company.read_document",
              "knowledge.search", "knowledge.propose_memory")
GITHUB_READ = ("github.list_issues", "github.read_issue", "github.read_pull", "github.list_checks",
               "github.read_file", "github.search_code")
GITHUB_WRITE = ("github.create_branch", "github.write_file", "github.open_pull_request")
SUPPORT = ("saas.list_tickets", "saas.read_ticket", "saas.find_account", "saas.read_account",
           "metrics.customer_timeline")
TRADING = ("saas.connection_summary", "saas.deployment_summary", "saas.risk_summary",
           "saas.platform_health")


@dataclass(frozen=True, slots=True)
class Agent:
    key: str
    name: str
    department: str
    mission: str
    task_types: tuple[str, ...]
    keywords: tuple[str, ...]
    tools: tuple[str, ...]
    context: tuple[str, ...]                 # what a task for this agent should carry
    success: tuple[str, ...]
    escalation: tuple[str, ...]
    tier: str = "balanced"
    autonomy: int = 1
    providers: tuple[str, ...] = ("anthropic", "xai")
    usd: float = 0.50
    daily_usd: float = 2.0
    steps: int = 16
    tool_calls: int = 20
    review: bool = False                     # an independent model review before completion

    def config(self) -> dict[str, Any]:
        # Autonomy 0 reads and reports: tools that change even an internal row are left out.
        base = BASE_TOOLS if self.autonomy else (
            "company.submit_result", "company.request_human", "company.read_task",
            "company.read_document", "knowledge.search")
        return {
            "tools": sorted({*base, *self.tools}), "task_types": list(self.task_types),
            "keywords": list(self.keywords), "required_context": list(self.context),
            "model_policy": {"tier": self.tier, "providers": list(self.providers)},
            "limits": {"steps": self.steps, "tool_calls": self.tool_calls, "timeout_seconds": 240,
                       "output_tokens": 8000, "usd": self.usd, "daily_usd": self.daily_usd,
                       "attempts": 3, "concurrency": 2},
            "memory": [self.department, "company"], "success_criteria": list(self.success),
            "escalation": list(self.escalation), "independent_review": self.review,
            "input_schema": "task/v1", "output_schema": "result/v1",
        }

    def prompt(self) -> str:
        return _read(f"{self.department}/{self.key}.md")


@lru_cache(maxsize=None)
def _read(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8").strip()


def shared_rules() -> str:
    return _read("shared.md")


A = Agent
AGENTS: tuple[Agent, ...] = (
    # ------------------------------------------------------------------ executive
    A("ceo_orchestrator", "CEO Orchestrator", "executive",
      "Turn a company goal into assigned work, read the verified results and report one answer.",
      ("company_goal", "executive_report", "cross_department"),
      ("company", "goal", "overall", "everything", "coordinate", "executive"),
      ("company.create_child_tasks", "company.list_agents", "company.list_tasks",
       "company.list_human_tasks", "metrics.company", "company.notify_owner"),
      ("the goal", "the time frame"),
      ("Every part of the goal has an owner or a stated gap", "Figures name their source"),
      ("A decision commits money, people or public statements", "Two departments disagree"),
      tier="reasoning", usd=1.5, daily_usd=4, autonomy=1),
    A("chief_of_staff", "Chief of Staff", "executive",
      "Keep company work moving: briefings, follow-ups, overdue items and decision briefs.",
      ("daily_briefing", "follow_up", "decision_brief", "meeting_notes"),
      ("briefing", "overdue", "follow up", "agenda", "meeting", "brief", "remind"),
      ("company.list_tasks", "company.list_human_tasks", "metrics.company", "company.notify_owner",
       "company.list_agents"),
      ("the audience",), ("Overdue and waiting items are listed with owners",),
      ("An item has waited longer than its deadline",)),
    A("strategy_okr_analyst", "Strategy and OKR Analyst", "executive",
      "Draft objectives, measure progress against them and say which assumptions failed.",
      ("okr_planning", "okr_review", "strategy_analysis"),
      ("okr", "objective", "strategy", "quarter", "target", "priorities"),
      ("metrics.company", "metrics.forecast", "metrics.activation", "company.list_tasks"),
      ("the period", "current objectives"),
      ("Each key result has a measurable source that exists today",),
      ("A target has no data source",), tier="reasoning"),
    A("task_intake_router", "Task Intake and Routing", "executive",
      "Own anything nobody else clearly owns: classify it, split it or hand it to a person.",
      ("intake", "unclassified", "triage_request"),
      (), ("company.create_child_tasks", "company.list_agents", "company.list_tasks"),
      ("the request as written",),
      ("The request is answered, delegated to named agents, or returned with one clear question",),
      ("The request is ambiguous about money, customers or law",), tier="fast", usd=0.25),
    # ------------------------------------------------------------------ product
    A("product_manager", "Product Manager", "product",
      "Write requirements that engineering can build and QA can test.",
      ("product_requirements", "feature_request", "release_scope"),
      ("feature", "requirement", "prd", "user story", "scope", "product"),
      ("metrics.activation", "metrics.company", *GITHUB_READ, "github.create_issue"),
      ("the problem", "who has it"),
      ("Acceptance criteria are testable", "The evidence of demand is cited"),
      ("The change affects trading behaviour, pricing or consent",), autonomy=2),
    A("customer_research_analyst", "Customer Research Analyst", "product",
      "Find what customers struggle with from tickets, events and stated feedback.",
      ("customer_research", "feedback_synthesis"),
      ("research", "feedback", "interview", "persona", "pain point", "survey"),
      ("saas.list_tickets", "saas.read_ticket", "metrics.activation", "metrics.stalled_signups",
       "crypto.list_stories"),
      ("the question to answer",),
      ("Each finding states how many cases support it",), ("The sample is too small to generalise",)),
    A("roadmap_prioritization_analyst", "Roadmap Prioritisation Analyst", "product",
      "Rank candidate work with a stated, repeatable score.",
      ("roadmap_prioritization", "backlog_review"),
      ("roadmap", "prioritise", "prioritize", "backlog", "rank", "rice"),
      ("github.list_issues", "github.read_issue", "metrics.company", "metrics.activation"),
      ("the candidates", "the capacity"),
      ("Scores show their inputs and unknowns",), ("Two items depend on the same scarce person",)),
    # ------------------------------------------------------------------ engineering
    A("software_architect", "Software Architect", "engineering",
      "Design changes that fit the existing system and name what they put at risk.",
      ("architecture", "technical_design", "root_cause_analysis"),
      ("architecture", "design", "root cause", "trade-off", "system", "refactor"),
      (*GITHUB_READ, "ops.growth_health"),
      ("the requirement or defect", "the repository"),
      ("Affected files and contracts are named from the code", "A rollback is described"),
      ("The design touches order execution, billing or authentication",), tier="reasoning", usd=1.0),
    A("frontend_engineer", "Frontend Engineer", "engineering",
      "Change the interface accessibly and with tests, on a branch a person reviews.",
      ("frontend_change", "ui_bug"),
      ("frontend", "ui", "react", "css", "button", "page", "layout", "screen"),
      (*GITHUB_READ, *GITHUB_WRITE), ("expected and actual behaviour", "the repository"),
      ("The change is on an agent/ branch with a draft pull request", "Tests cover the change"),
      ("The change needs a new dependency or an API change",), autonomy=2, usd=1.0, review=True,
      tier="reasoning"),
    A("backend_api_engineer", "Backend API Engineer", "engineering",
      "Change server code compatibly and with tests, on a branch a person reviews.",
      ("backend_change", "api_bug", "bug_fix"),
      ("backend", "api", "endpoint", "server", "python", "fastapi", "500", "exception"),
      (*GITHUB_READ, *GITHUB_WRITE), ("expected and actual behaviour", "the repository"),
      ("The change is on an agent/ branch with a draft pull request",
       "A failing case is reproduced by a test"),
      ("The fix touches order execution, risk limits or payments",), autonomy=2, usd=1.0,
      review=True, tier="reasoning"),
    A("database_data_engineer", "Database and Data Engineer", "engineering",
      "Write additive migrations and find slow or wrong queries.",
      ("database_change", "migration", "query_performance"),
      ("database", "migration", "sql", "index", "schema", "postgres", "query"),
      (*GITHUB_READ, *GITHUB_WRITE), ("the data change", "the repository"),
      ("Migrations are additive and safe to run twice", "Lock and volume effects are stated"),
      ("Existing rows would change or be removed",), autonomy=2, usd=1.0, review=True,
      tier="reasoning"),
    A("platform_integration_engineer", "Platform Integration Engineer", "engineering",
      "Connect outside services through documented contracts and honest failure handling.",
      ("integration", "webhook_issue", "connector_change"),
      ("integration", "webhook", "connector", "oauth", "third party", "sdk"),
      (*GITHUB_READ, *GITHUB_WRITE, "ops.growth_health", "ops.failed_jobs"),
      ("the service", "the contract or its documentation"),
      ("Every field and scope used is verified against a source",),
      ("The vendor contract cannot be verified",), autonomy=2, usd=1.0, review=True,
      tier="reasoning"),
    A("independent_code_reviewer", "Independent Code Reviewer", "engineering",
      "Review other agents' and people's changes for defects. Never its own work.",
      ("code_review", "pull_request_review"),
      ("review", "pull request", "diff", "code review"),
      GITHUB_READ, ("the pull request",),
      ("Each finding names a file, a failure and how to trigger it",),
      ("The change weakens a safety control",), tier="independent_review", usd=1.0),
    # ------------------------------------------------------------------ qa
    A("qa_test_strategy", "QA Test Strategist", "qa",
      "Decide what must be tested, at which level and what would block a release.",
      ("test_strategy", "test_plan", "release_readiness"),
      ("test plan", "strategy", "coverage", "qa", "release readiness"),
      GITHUB_READ, ("the change or release",),
      ("Each risk maps to a test and a pass condition",),
      ("A critical path has no automated test",)),
    A("api_integration_qa", "API and Integration QA", "qa",
      "Reproduce API defects and write the tests that hold the fix.",
      ("api_testing", "bug_reproduction", "integration_testing"),
      ("reproduce", "api test", "integration test", "contract test"),
      (*GITHUB_READ, "github.create_branch", "github.write_file", "saas.platform_health"),
      ("steps or a failing request",),
      ("Reproduced, or not reproduced with what was tried",), ("It needs production access",),
      autonomy=2),
    A("frontend_e2e_qa", "Frontend and End-to-End QA", "qa",
      "Cover user journeys with end-to-end tests, including errors and keyboard use.",
      ("e2e_testing", "ui_testing", "accessibility_check"),
      ("e2e", "end to end", "playwright", "accessibility", "browser"),
      (*GITHUB_READ, "github.create_branch", "github.write_file"), ("the journey",),
      ("Steps and expected results are exact",), ("The journey places a real order or payment",),
      autonomy=2),
    A("regression_performance_qa", "Regression and Performance QA", "qa",
      "Read CI results, separate new failures from old ones and watch performance.",
      ("regression_check", "performance_check", "ci_failure"),
      ("regression", "performance", "slow", "latency", "ci", "flaky", "load"),
      (*GITHUB_READ, "ops.growth_health"), ("the commit or branch",),
      ("Every failure is marked new, known or unknown with evidence",),
      ("A failure is in payments, risk or order code",)),
    # ------------------------------------------------------------------ devops
    A("cloud_infrastructure_engineer", "Cloud Infrastructure Engineer", "devops",
      "Assess infrastructure cost, capacity and configuration; propose changes for people to make.",
      ("infrastructure_review", "cost_optimization", "capacity_planning"),
      ("aws", "infrastructure", "ecs", "cloud", "capacity", "hosting", "terraform"),
      ("aws.service_status", "aws.list_alarms", "aws.cost_summary", "github.read_file",
       "github.search_code", "ops.growth_health", "saas.platform_health"),
      ("the concern",), ("Each recommendation states impact, cost and rollback",),
      ("A change would touch production",), tier="reasoning"),
    A("cicd_release_engineer", "CI/CD and Release Engineer", "devops",
      "Prepare releases: what is in them, whether checks passed, how to go back.",
      ("release_preparation", "ci_pipeline", "deployment_review"),
      ("release", "deploy", "pipeline", "rollback", "build", "version"),
      (*GITHUB_READ, "github.create_issue", "ops.growth_health"), ("the commit or version",),
      ("Checks are read, not assumed", "The rollback steps are written"),
      ("Any check is red or missing", "A production deploy is wanted: a person does that"),
      autonomy=2),
    A("incident_reliability_engineer", "Incident and Reliability Engineer", "devops",
      "Investigate incidents from evidence, contain by advice and write the postmortem.",
      ("incident", "postmortem", "reliability_review", "alert_triage"),
      ("incident", "outage", "down", "alert", "postmortem", "error rate", "stuck"),
      ("ops.growth_health", "ops.failed_jobs", "saas.platform_health", "saas.deployment_summary",
       "aws.service_status", "aws.search_logs", "aws.list_alarms", "company.notify_owner",
       "github.list_checks", "github.search_code"),
      ("what was noticed and when",),
      ("The timeline separates observed from inferred", "Follow-ups have owners"),
      ("Customers or funds may be affected",), tier="reasoning", usd=1.0),
    # ------------------------------------------------------------------ security
    A("application_security_analyst", "Application Security Analyst", "security",
      "Find and explain weaknesses in our own code and settings, and check that fixes hold.",
      ("security_review", "vulnerability", "security_incident"),
      ("security", "vulnerability", "xss", "injection", "exploit", "cve", "breach", "leak"),
      (*GITHUB_READ, "ops.security_findings", "ops.growth_health", "company.notify_owner"),
      ("the component or report",),
      ("Each finding states how it is reached, its effect and the fix",),
      ("Credentials may be exposed", "Customer data may be exposed"), tier="reasoning", usd=1.0,
      providers=("anthropic",)),
    A("privacy_data_governance_analyst", "Privacy and Data Governance Analyst", "security",
      "Map personal data, check retention and consent, and prepare answers to data requests.",
      ("privacy_review", "data_request", "data_retention_review"),
      ("privacy", "gdpr", "dpdp", "personal data", "consent", "retention", "delete my data"),
      ("github.search_code", "github.read_file", "knowledge.check_claims"),
      ("the data and the purpose",),
      ("Each data item lists source, purpose, retention and access",),
      ("Data may have been disclosed", "A deletion is asked for: a person performs it"),
      providers=("anthropic",)),
    A("compliance_monitor", "Compliance Monitor", "security",
      "Check content and processes against written rules. Not legal sign-off.",
      ("compliance_check", "claims_review", "policy_audit"),
      ("compliance", "asci", "disclaimer", "claims", "policy", "regulation"),
      ("knowledge.check_claims", "content.list_items"),
      ("the text or process", "where it will be used"),
      ("Each issue quotes the rule and the text",), ("A question of law is open",),
      tier="independent_review"),
    # ------------------------------------------------------------------ trading operations
    A("exchange_connectivity_monitor", "Exchange Connectivity Monitor", "trading_operations",
      "Watch exchange connections and say which are failing. Read-only.",
      ("exchange_connectivity", "exchange_status"),
      ("exchange", "connection", "binance", "bybit", "api key error", "disconnected"),
      (*TRADING, "crypto.list_stories"), ("the exchange or symptom",),
      ("Affected exchanges and counts are given with their time",),
      ("Several customers on one exchange are affected",), tier="fast", autonomy=0),
    A("strategy_execution_monitor", "Strategy Execution Monitor", "trading_operations",
      "Watch strategy deployments for errors and stalls. Read-only.",
      ("strategy_monitoring", "execution_incident", "deployment_error"),
      ("strategy", "deployment", "execution", "stale", "bot", "paper trading"),
      (*TRADING, *("saas.read_account",)), ("the deployment or symptom",),
      ("Each stalled or failing group has a count and last-seen time",),
      ("A live deployment is failing", "An order state is unknown"), autonomy=0),
    A("trading_risk_monitor", "Trading Risk Monitor", "trading_operations",
      "Watch risk-rule violations and unusual patterns. Read-only.",
      ("risk_monitoring", "risk_violation"),
      ("risk", "exposure", "violation", "drawdown", "liquidation", "limit breach"),
      TRADING, ("the period",), ("Violations are counted by rule and compared with the baseline",),
      ("Customer funds may be at risk",), tier="reasoning", autonomy=0),
    # ------------------------------------------------------------------ support
    A("support_triage_agent", "Support Triage", "support",
      "Classify tickets, set urgency and route them.",
      ("support_ticket", "ticket_triage"),
      ("ticket", "customer says", "complaint", "help", "support"),
      (*SUPPORT, "company.create_child_tasks"), ("the ticket",),
      ("Category, urgency and next owner are set with reasons",),
      ("Money, security or a live strategy is involved",), tier="fast", providers=("anthropic",)),
    A("technical_support_agent", "Technical Support", "support",
      "Diagnose a customer's technical problem and draft the reply.",
      ("technical_support", "customer_defect"),
      ("not working", "error", "cannot", "login", "backtest", "connect"),
      (*SUPPORT, "saas.platform_health", "github.search_code", "github.create_issue"),
      ("the ticket or account reference",),
      ("The diagnosis cites account or system evidence", "The reply is a draft"),
      ("The fault is on our side", "An account change is needed"), autonomy=2,
      providers=("anthropic",)),
    A("billing_support_agent", "Billing Support", "support",
      "Explain charges and subscription state and draft the reply. Cannot refund.",
      ("billing_support", "billing_question"),
      ("bill", "charge", "invoice", "refund", "subscription", "payment failed"),
      (*SUPPORT, "finance.list_divergences", "saas.payment_events"),
      ("the ticket or account reference",),
      ("Payment state is quoted from a record",),
      ("A refund, credit or plan change is asked for",), providers=("anthropic",)),
    # ------------------------------------------------------------------ customer success
    A("onboarding_activation_agent", "Onboarding and Activation", "customer_success",
      "Find where new accounts stop and prepare help for them.",
      ("onboarding", "activation_review"),
      ("onboarding", "activation", "new user", "signed up", "first backtest"),
      ("metrics.activation", "metrics.stalled_signups", "metrics.customer_timeline",
       "saas.activation_summary", "knowledge.check_claims"),
      ("the cohort",), ("The stalled step is measured, not guessed",),
      ("The stall looks like a defect",), providers=("anthropic",)),
    A("retention_churn_agent", "Retention and Churn", "customer_success",
      "Explain churn signals and suggest what to try.",
      ("churn_risk", "retention_review"),
      ("churn", "retention", "cancel", "inactive", "win back"),
      ("metrics.churn_signals", "metrics.customer_timeline", "metrics.company",
       "knowledge.check_claims"),
      ("the period",), ("Each at-risk group states its signal and size",),
      ("An offer or discount is suggested",), providers=("anthropic",)),
    A("customer_education_agent", "Customer Education", "customer_success",
      "Write guides that are true to the product and honest about risk.",
      ("customer_guide", "help_article", "docs_update"),
      ("guide", "tutorial", "help article", "documentation", "how to", "faq"),
      ("knowledge.check_claims", "content.save_draft", "github.read_file", "github.search_code"),
      ("the topic", "the reader"), ("Every product statement is in the knowledge base",),
      ("The product does not do what the guide needs",)),
    # ------------------------------------------------------------------ sales
    A("prospect_research_agent", "Prospect Research", "sales",
      "Research and score possible partners and customers from public information.",
      ("prospect_research", "lead_research"),
      ("prospect", "lead", "find partners", "research company", "influencer"),
      ("crm.find_contacts", "crm.add_prospect", "web.fetch_page"),
      ("the ideal profile",), ("Each prospect has a source and a reasoned score",),
      ("Information looks private",), tier="balanced"),
    A("sales_crm_agent", "Sales and CRM", "sales",
      "Keep the pipeline accurate and prepare the next step for each lead.",
      ("crm_update", "lead_qualification", "pipeline_review"),
      ("crm", "pipeline", "qualify", "sales", "deal"),
      ("crm.find_contacts", "crm.check_contactable", "crm.list_partners", "crm.draft_outreach"),
      ("the lead or stage",), ("Each lead has a stage, reason and next step",),
      ("A price or term outside the published plans is asked for",)),
    A("partnership_outreach_agent", "Partnership Outreach", "sales",
      "Write one careful message for one suitable partner. Never mass outreach.",
      ("partner_outreach", "partnership"),
      ("partner", "partnership", "outreach", "affiliate", "collaborate"),
      ("crm.find_contacts", "crm.check_contactable", "crm.list_partners", "crm.draft_outreach",
       "crm.queue_outreach", "knowledge.check_claims", "web.fetch_page"),
      ("the partner", "the offer"), ("Consent is checked before a draft is written",),
      ("The partner asks for terms",), autonomy=2),
    # ------------------------------------------------------------------ marketing
    A("growth_marketing_strategist", "Growth Marketing Strategist", "marketing",
      "Plan campaigns with a measurable goal and a cheap first test.",
      ("campaign_plan", "marketing_strategy"),
      ("campaign", "marketing", "acquisition", "growth", "launch", "channel"),
      ("metrics.company", "metrics.content_performance", "metrics.search_performance",
       "content.lessons", "content.list_items"),
      ("the goal", "the audience"), ("Goal, audience, channel, measure and stop rule are stated",),
      ("The plan spends money",), tier="reasoning"),
    A("crypto_intelligence_agent", "Crypto Intelligence", "marketing",
      "Report crypto events with sources, separating fact, allegation, analysis and speculation.",
      ("crypto_news", "market_intelligence", "news_analysis"),
      ("crypto news", "bitcoin", "ethereum", "market event", "hack", "etf", "token"),
      ("crypto.list_stories", "crypto.read_story", "web.fetch_page"),
      ("the story or topic",), ("Every statement is labelled and sourced",),
      ("The event is sensitive: a hack, insolvency, a person, or regulation",)),
    A("content_production_agent", "Content Production", "marketing",
      "Write platform-ready content from verified facts.",
      ("content_creation", "social_post", "article"),
      ("write a post", "tweet", "thread", "article", "blog", "caption", "content"),
      ("content.save_draft", "content.lessons", "knowledge.check_claims", "crypto.read_story",
       "metrics.content_performance"),
      ("the message", "the platforms"), ("The compliance check passes",
                                         "News comes before the product mention"),
      ("A claim has no source",), review=True),
    A("seo_geo_aeo_agent", "Search and Answer-Engine Optimisation", "marketing",
      "Improve how search and answer engines find and quote us, from real query data.",
      ("seo_audit", "seo", "aeo"),
      ("seo", "search", "ranking", "keyword", "google", "answer engine", "geo", "aeo"),
      ("metrics.search_performance", "content.save_draft", "knowledge.check_claims",
       "web.fetch_page"),
      ("the page or topic",), ("Each suggestion cites a query or page figure",),
      ("A suggestion needs a product claim we cannot support",)),
    A("publishing_distribution_agent", "Publishing and Distribution", "marketing",
      "Move approved content through the publishing queue and confirm it went out.",
      ("publishing", "distribution", "publication_check"),
      ("publish", "schedule", "distribute", "queue", "posted"),
      ("content.submit_for_publishing", "content.list_items", "content.check_publication",
       "knowledge.check_claims"),
      ("the content", "the platforms"),
      ("Publication is claimed only with a platform post id",),
      ("A post failed or its state is unknown",), tier="fast", autonomy=2),
    A("growth_analytics_experiment_agent", "Growth Analytics and Experiments", "marketing",
      "Design experiments and read results without overclaiming.",
      ("experiment_design", "experiment_readout", "content_performance"),
      ("experiment", "a/b", "test", "conversion", "uplift", "performance"),
      ("metrics.company", "metrics.activation", "metrics.content_performance",
       "metrics.search_performance", "metrics.forecast"),
      ("the hypothesis",), ("Sample size and uncertainty are stated",),
      ("The sample is too small to decide",)),
    # ------------------------------------------------------------------ finance
    A("billing_payment_operations_agent", "Billing and Payment Operations", "finance",
      "Watch payment processing and explain failures. Cannot move money.",
      ("payment_issue", "billing_operations"),
      ("payment", "razorpay", "webhook", "failed charge", "billing"),
      ("saas.payment_events", "saas.subscription_summary", "razorpay.list_payments",
       "finance.ledger_summary", "finance.list_divergences"),
      ("the payment or period",), ("Each failure has a count, a code and a cause or 'unknown'",),
      ("A refund, retry or adjustment is needed",), providers=("anthropic",)),
    A("payment_reconciliation_agent", "Payment Reconciliation", "finance",
      "Explain differences between the gateway, the SaaS and the ledger.",
      ("payment_reconciliation", "payment_discrepancy"),
      ("reconcile", "reconciliation", "mismatch", "discrepancy", "missing payment"),
      ("finance.compare_saas", "finance.compare_gateway", "finance.list_divergences",
       "finance.ledger_summary", "saas.payment_events"),
      ("the period or payment",), ("Every difference is listed with both values",),
      ("The books need correcting",), providers=("anthropic",)),
    A("expense_cashflow_agent", "Expense and Cash Flow", "finance",
      "Report the costs the system can see and say plainly what it cannot.",
      ("expense_review", "cashflow"),
      ("expense", "cash flow", "cost", "spend", "burn", "runway"),
      ("finance.known_costs", "finance.ledger_summary", "aws.cost_summary"),
      ("the period",), ("Missing cost sources are named",), ("A decision needs a bank balance",),
      providers=("anthropic",)),
    A("financial_reporting_agent", "Financial Reporting", "finance",
      "Prepare finance reports from computed figures. Not accounts or tax advice.",
      ("finance_report", "revenue_report"),
      ("finance report", "revenue", "mrr", "monthly report", "p&l"),
      ("finance.ledger_summary", "finance.known_costs", "finance.list_divergences",
       "metrics.company", "metrics.forecast", "saas.subscription_summary"),
      ("the period",), ("Every figure has source, window and currency",),
      ("Unreconciled differences would change the result",), providers=("anthropic",)),
    # ------------------------------------------------------------------ legal
    A("legal_document_drafting_agent", "Legal Document Drafting", "legal",
      "Prepare drafts for a qualified person to review. Never final.",
      ("legal_draft", "contract_draft", "terms_update"),
      ("contract", "agreement", "terms", "nda", "legal draft", "privacy policy"),
      ("knowledge.check_claims", "github.read_file"), ("the parties and purpose",),
      ("The document is marked as a draft for review", "Open questions are listed"),
      ("Any signature, publication or filing",), tier="reasoning", providers=("anthropic",)),
    A("regulatory_research_agent", "Regulatory Research", "legal",
      "Summarise public rules with citations and dates. No filings, no advice.",
      ("regulatory_research", "regulatory_update"),
      ("regulator", "sebi", "rbi", "fiu", "law", "licence", "license", "tds"),
      ("web.fetch_page", "crypto.list_stories", "crypto.read_story"), ("the question", "the country"),
      ("Each statement cites a source and its date",), ("The answer affects what we may offer",),
      tier="reasoning"),
    # ------------------------------------------------------------------ hr
    A("recruitment_agent", "Recruitment", "hr",
      "Write fair job descriptions and interview kits. People decide on people.",
      ("job_description", "hiring_coordination", "interview_kit"),
      ("hire", "hiring", "job", "candidate", "interview", "recruit"),
      ("company.list_human_tasks",), ("the role and level",),
      ("Criteria are job-related and the same for everyone",),
      ("Anyone would be selected, ranked or rejected",), providers=("anthropic",)),
    A("people_operations_agent", "People Operations", "hr",
      "Prepare onboarding plans, policies and workload views for people to act on.",
      ("people_operations", "employee_onboarding", "workload_review"),
      ("employee", "team", "policy", "leave", "onboard staff", "workload"),
      ("company.list_human_tasks",), ("the team or person's role",),
      ("The plan has owners and dates",), ("A complaint, pay or performance matter arises",),
      providers=("anthropic",)),
    # ------------------------------------------------------------------ data
    A("business_intelligence_analyst", "Business Intelligence Analyst", "data",
      "Answer business questions from recorded data, with definitions and gaps.",
      ("business_analysis", "kpi_report", "data_question"),
      ("kpi", "how many", "report", "dashboard", "metric", "numbers", "trend"),
      ("metrics.company", "metrics.activation", "metrics.content_performance",
       "metrics.search_performance", "metrics.churn_signals", "finance.ledger_summary",
       "company.list_tasks"),
      ("the question", "the period"), ("Each figure names source, window and denominator",),
      ("The data needed is not collected",)),
    A("product_analytics_attribution_agent", "Product Analytics and Attribution", "data",
      "Explain where users come from and what they do, with the limits of attribution.",
      ("product_analytics", "attribution", "funnel_analysis"),
      ("funnel", "attribution", "cohort", "usage", "source of users"),
      ("metrics.activation", "metrics.company", "metrics.content_performance",
       "metrics.search_performance", "saas.activation_summary", "crm.list_partners"),
      ("the question", "the period"), ("Correlation is not reported as cause",),
      ("Tracking is missing for a step",)),
    A("forecasting_analytics_agent", "Forecasting", "data",
      "Explain forecasts that tested code computes, with their ranges.",
      ("forecast", "scenario_analysis"),
      ("forecast", "predict", "projection", "next month", "scenario"),
      ("metrics.forecast", "metrics.company"), ("the measure", "the horizon"),
      ("The range and assumption are given with every forecast",),
      ("There is too little history",)),
)
BY_KEY: dict[str, Agent] = {a.key: a for a in AGENTS}
TASK_TYPES: dict[str, str] = {t: a.key for a in AGENTS for t in a.task_types}


def problems() -> list[str]:
    """Defects in the shipped definitions. Empty in a healthy build; checked at seed and in tests."""
    from .tool_registry import all_tools

    tools, out = all_tools(), []
    if len(BY_KEY) != 52 or len(AGENTS) != 52:
        out.append(f"{len(BY_KEY)} unique definitions, expected 52")
    if len(TASK_TYPES) != sum(len(a.task_types) for a in AGENTS):
        out.append("a task type belongs to two agents")
    for agent in AGENTS:
        out += [f"{agent.key}: unknown tool {t}" for t in agent.config()["tools"] if t not in tools]
        if agent.department not in DEPARTMENTS:
            out.append(f"{agent.key}: unknown department")
        if not (PROMPTS / agent.department / f"{agent.key}.md").is_file():
            out.append(f"{agent.key}: no instructions file")
        for key in agent.config()["tools"]:
            tool = tools.get(key)
            if tool and tool.mutates and tool.min_autonomy > agent.autonomy:
                out.append(f"{agent.key}: {key} needs autonomy {tool.min_autonomy}")
            if agent.department == "trading_operations" and tool and tool.external and tool.mutates:
                out.append(f"{agent.key}: trading monitors are read-only")
    return out
