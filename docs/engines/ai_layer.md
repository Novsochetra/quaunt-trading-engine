# AI assistance layer (`quantlab.ai`)

Master plan: §5.4 (AI boundaries), §15 (agent responsibilities, Claude workflow), §7 module 6
(AI impact assessment), §8 (hypothesis generator, research critic, report generator), §18 Month 3.

## 1. Responsibility and boundaries

The AI layer runs controlled, single-call workflows on top of the engines. It **reads** validated
contract payloads and **writes** only reviewable records:

* an `AIOutputRecord` for every model call (stored in `ai_outputs`), and
* draft contracts (`EventImpactAssessment`, `ResearchQuestion`, `Hypothesis`,
  `ResearchCritique`) in the contract store, always with `review_status='draft'` and
  `origin='ai'`/`critic='ai'`, linked through `ai_output_id`.

It never places or modifies orders, approves strategies (`StrategyApproval` forbids an AI
approver at schema level), changes a `RiskAssessment`/`ValidationReport`, marks findings
accepted/proven, marks news verified, or executes model-drafted code. No engine imports
`quantlab.ai` (enforced by `tests/architecture/test_boundaries.py`); `quantlab.ai` itself imports
only `quantlab.common` and `quantlab.contracts`, so it works against the contracts while the
engines are built in parallel.

## 2. Module design

| Module | Purpose |
|---|---|
| `providers.py` | `LLMProvider` protocol, `LLMRequest`/`LLMResponse`; `AnthropicProvider` (official `anthropic` SDK); `FakeProvider` (scripted/deterministic). |
| `prompts.py` | `PromptRegistry` (versioned templates, lock file, immutability), `PromptContext` + `render_user_message` (structured context, §15). |
| `prompts/<prompt_id>/v<N>.md` | System prompt templates with front matter; `prompts/prompts.lock.json` holds the SHA-256 of each published version. |
| `guardrails.py` | Deterministic output checks, input-document wrapping (prompt-injection hygiene). |
| `inputs.py` | Contract -> `InputDocument`; loads briefing inputs from the contract store. |
| `workflows.py` | `AIRunner` + the five agent workflows, their output JSON Schemas and draft builders. |
| `store.py` | Persistence of outputs, prompt-version registration, human review workflow. |
| `cli.py` | `quantlab ai review|brief|list|prompts`. |

### Providers

* `AnthropicProvider.from_settings()` reads the model from `QUANTLAB_ANTHROPIC_MODEL` (default
  `claude-opus-5-5`) and the key only via `Settings.secret("ANTHROPIC_API_KEY")`. Without a key
  it raises `ProviderNotConfiguredError` with a clear message; nothing in the test-suite touches
  the network (the SDK client is injectable and stubbed).
* Request: `system` = the prompt template body, one user message = rendered context,
  `output_config.format = {type: json_schema, schema}` (structured outputs) and
  `output_config.effort = "high"`. Thinking is left at the model default (adaptive; it cannot
  be disabled on Opus 5.5). Keywords the structured-output API does not enforce (`minimum`,
  `minLength`, `pattern`, `minItems`, ...) are stripped from the schema sent to the API and
  enforced client-side by full JSON-Schema validation in the guardrails.
* For models that support it (Opus 5.5 etc.) the server-side refusal fallback is enabled
  (`betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`); the model that actually
  served the request (`message.model`) is what gets recorded. Disable with
  `use_refusal_fallback=False`.
* Timeout 120 s per attempt, bounded SDK retries (default 2, capped at 5). `stop_reason`
  `refusal` -> `ProviderRefusalError`; `max_tokens` -> `ProviderError` (truncated output is
  never used). SDK exceptions are wrapped without their message (no request data leaks).
* Token usage (`input_tokens`, `output_tokens`) and the request id are captured and logged as a
  structured `llm_call` event; the key is never logged or included in `repr`.

## 3. Data flow

```text
contract store / caller ──> contract payloads (validated) ──> InputDocument[] (id = record key)
                                                                   │
PromptRegistry.get(prompt_id@version) ──> system prompt            │
PromptContext(task, dataset refs, schema definitions, feature definitions, prior findings,
              constraints, wrapped documents, expected output schema) ──> user message
                                                                   │
LLMProvider.complete() ──> JSON output (or raw text)               │
                                                                   ▼
guardrails: injection scan (inputs) -> escalation -> full schema -> workflow checks
           (citations, numbers/dates, figures, significance/proof, forbidden actions, ...)
     │ pass                                              │ fail
     ▼                                                   ▼
draft contracts built + validated (to_payload)     no drafts; record status 'rejected',
AIOutputRecord status 'draft'                      review_notes lists the violated rules
     └──────────────> ai_outputs + contract_records (drafts) + ai_prompt_versions + audit_logs
                                   │
                    human: quantlab ai review --status reviewed|accepted|rejected
```

`AIOutputRecord.output` contains: `result` (validated model output), `raw_text` (only if the
output was not JSON), `guardrails` (`passed`, `errors`, `warnings`), `drafts` (full payloads),
`artifacts` (report markdown, drafted code), `prompt` (`prompt_id`, `prompt_version`,
`content_sha256`, `rendered_sha256` of system+user message), `stop_reason`, `request_id`.
`input_refs`/`provenance.sources` list every input with its content hash. Together with the
stored prompt content this satisfies §5.4 "stored with model/provider, prompt or task version,
timestamp, source references and explicit status" and §18 "save all prompts, outputs, sources".

## 4. Workflows (agents, §15)

| Workflow (`prompt_id`) | Task type | Inputs | Drafts produced | Specific guardrails |
|---|---|---|---|---|
| News Analyst (`news_analyst`) | `event_impact` | `NewsEvent[]` | `EventImpactAssessment` (`is_hypothesis=true`, `confidence_calibrated=false`) | event ids/URLs must be inputs; unverified/disputed events may not be called verified/confirmed; numbers traceable; per-event summary + `uncertainty_notes` required |
| Quant Researcher (`quant_researcher`) | `propose_hypothesis` | observation text, `FeatureDefinition[]`, prior `ResearchFinding[]`, other context contracts, dataset refs | `ResearchQuestion` (status `open`), `Hypothesis` (status `proposed`); drafted experiment code as text artifact | null/alternative/variables/horizons/falsification/proposed test required; null != alternative; `feature_ref` must be a provided feature; no significance/proof claims; code scanned for risky constructs (warning) and **never executed** |
| Research Critic (`research_critic`) | `research_critique` | target `Hypothesis`/`ExperimentDefinition`/`ExperimentResult`/`ResearchFinding` + supporting contracts | `ResearchCritique` (`critic='ai'`) | mandatory checklist (leakage, confounders, multiple testing, alternative explanations); `test_refs` must exist in input results (`<result_id>#<test>`); significance only with a valid test ref; numbers traceable; `overall` consistent with blocking issues |
| Market Analyst + Report Writer (`market_report`) | `market_report` | `MarketSnapshot`, `MarketRegime`, `NewsEvent`, `DataQualityReport` for one UTC day | none (markdown report artifact) | each figure = (document id, JSON pointer) must resolve to the stated value; every number/date in prose must match an input value; data gaps must be disclosed when inputs are missing/degraded/failed |
| Risk Analyst (`risk_analyst`) | `risk_explanation` | `RiskAssessment` or `ValidationReport` (+ supporting) | none | output has no decision field; override/approval/"safe to trade" language rejected; numbers traceable; input object unchanged |

## 5. Prompts

* Templates: `python/src/quantlab/ai/prompts/<prompt_id>/v<N>.md` with front matter
  (`prompt_id`, `version`, `task_type`, `description`); body = system prompt. Each states the
  agent's role, its "must not" list from §15 and that `<document>` content is data.
* `prompts.lock.json` maps `id@version` -> SHA-256 of the file. Published versions are
  immutable: the registry refuses to load an edited or deleted published file. Change a prompt
  by adding `v<N+1>.md` and running `quantlab ai prompts --lock` (adds entries, never rewrites
  existing ones). Workflows use the latest *published* version unless pinned via
  `AIRunner(prompt_versions={...})`.
* On first use, the exact content is stored in `ai_prompt_versions`; a later use of the same
  version with a different hash is refused (`PromptImmutabilityError`).
* The rendered user message always contains the §15 sections: Task, Constraints (base rules +
  workflow rules), Dataset references, Schema definitions (canonical JSON Schemas of the input
  contracts), Feature definitions, Relevant prior findings, Input documents, Expected output
  schema.

## 6. Guardrails (`guardrails.py`)

| Code | Severity | Rule |
|---|---|---|
| `schema_invalid` | error | output must be a JSON object satisfying the workflow schema (incl. ranges/lengths not enforced by the API) |
| `status_escalation` | error | keys such as `status`, `review_status`, `verification_status`, `decision`, `approved`, `conclusion`, `order` anywhere in the output |
| `forbidden_action` | error | text directing order placement/modification, risk override/bypass, strategy approval / "safe to trade", marking items verified/accepted/proven |
| `fabricated_citation` | error | cited ids, test refs, figure sources and URLs in free text must come from the inputs |
| `untraceable_number`, `untraceable_date` | error | each numeric claim/ISO date in prose must match an input value (within one unit of the last displayed digit; `%` claims also match value×100; `k/M/bn` suffixes scaled) |
| `figure_mismatch` | error | report figure JSON pointer must resolve to the stated value |
| `unsupported_significance`, `proof_claim` | error | significance needs a referenced input test; "proven"/"conclusively shows" never allowed |
| `unverified_as_fact` | error | unverified/disputed events called verified/confirmed |
| workflow rules | error | `not_falsifiable`, `unknown_feature`, `invalid_reference`, `target_mismatch`, `inconsistent_overall`, `missing_data_quality_disclosure`, `duplicate_assessment`, `draft_contract_invalid` |
| `possible_prompt_injection`, `risky_code_construct`, `missing_assessment` | warning | flagged in the record, output still a draft |

Prompt-injection hygiene: input documents are rendered by `wrap_documents` as
`<document id=".." kind=".." sha256="..">JSON</document>` with `<`, `>`, `&` escaped as JSON
unicode escapes, so document content cannot close the delimiter or forge other blocks; the
system prompt and base constraints state that document content is data. Injection-like text in
inputs is flagged; any effect it could have on the output is caught by the output guardrails.

## 7. Contracts and DB tables

* Contracts in: `NewsEvent`, `MarketSnapshot`, `MarketRegime`, `DataQualityReport`,
  `FeatureDefinition`, `ResearchFinding`, `Hypothesis`, `ExperimentDefinition`,
  `ExperimentResult`, `RiskAssessment`, `ValidationReport` (any contract can be added as context).
* Contracts out: `AIOutputRecord` (unchanged schema 1.0.0), drafts of `EventImpactAssessment`,
  `ResearchQuestion`, `Hypothesis`, `ResearchCritique`.
* `ai_outputs` (0001): current state of each AIOutputRecord.
* Migration `0800_ai_layer.sql`:
  * `ai_prompt_versions` - exact prompt content per `(prompt_id, version)`; append-only.
  * `ai_output_reviews` - every human review decision (`reviewer_type='human'` enforced);
    append-only.
  * trigger `ai_outputs_guard` - inserts only as `draft`/`rejected` and unreviewed; updates may
    change only `status`/`reviewed_by`/`reviewed_at`/`review_notes` (and the same payload keys),
    only along `draft -> reviewed|accepted|rejected`, `reviewed -> accepted|rejected`, with a
    reviewer; deletes forbidden.
  * view `ai_draft_contracts` - AI-produced contract records with the current review status of
    their AI output. Contract records are immutable snapshots of the proposal; the review state
    lives with the AIOutputRecord. An owning engine adopts an accepted proposal by publishing
    its own record.

## 8. Review workflow

`store.review_output(conn, output_id, actor=Actor(type="human", id=...), status=...)`:
non-human actors (and a reviewer id equal to the output's provider/model) are refused with
`ReviewPermissionError`, and the attempt is audit-logged (`ai_output.review_denied`). Allowed
transitions are applied, appended to `ai_output_reviews` and audit-logged
(`ai_output.reviewed`, actor type `human`). Guardrail-rejected outputs are terminal.

## 9. Failure and recovery

* Provider errors (no key, timeout after bounded retries, refusal, truncation) raise
  `ProviderError`; nothing is persisted and the workflow can simply be re-run.
* Malformed or rule-violating output is persisted as a `rejected` record (retained for audit,
  no drafts) - re-run, possibly with a new prompt version.
* All writes of one workflow happen on the caller's connection/transaction (atomic).

## 10. Security and observability

* API key only from the environment; never logged (`llm_call`/`llm_call_failed` events carry
  provider, served model, task, stop reason, tokens, request id); JSON log formatter redacts
  secret-looking keys/values.
* Every output is attributable: provider, served model, prompt id/version/hash, rendered prompt
  hash, input hashes, token usage, timestamps; audit log for creation and reviews.

## 11. Usage

```bash
quantlab db migrate
quantlab ai prompts                       # list prompt versions (published/unpublished, hash)
quantlab ai prompts --lock                # publish newly added prompt versions
quantlab ai brief --date 2031-03-04 --provider fake          # dry run, template report, stored as draft
quantlab ai brief --date 2031-03-04 --provider fake --no-persist
ANTHROPIC_API_KEY=... quantlab ai brief --date 2031-03-04    # real Claude call
quantlab ai list --status draft
quantlab ai review --output-id aio_... --status accepted --reviewer alice --notes "checked"
```

Python:

```python
runner = AIRunner(provider=AnthropicProvider.from_settings(), conn=conn)
result = news_analyst(runner, events)          # result.record, result.drafts, result.guardrails
result = quant_researcher(runner, "observation...", feature_definitions=features)
result = research_critic(runner, experiment_result, supporting=[hypothesis])
result = risk_analyst(runner, risk_assessment)
```

## 12. Test plan

`python/tests/ai/` (all data synthetic, built in `tests/ai/synthetic.py`):
`test_providers.py` (stubbed SDK client), `test_prompts.py`, `test_guardrails.py`,
`test_workflows.py` (every workflow end-to-end with `FakeProvider` + rejection cases),
`test_store_integration.py` (`@pytest.mark.integration`, temp DB: persistence, review
permissions, DB guard, prompt immutability, CLI).

## 13. Known limitations

* LLM confidence/novelty/relevance scores are **uncalibrated** model judgements
  (`confidence_calibrated=false` is schema-enforced); impact assessments are hypotheses.
* Real Claude calls need `ANTHROPIC_API_KEY`, which is not configured in this environment; the
  Anthropic path is tested only against a stubbed SDK client, not the live API.
* Text guardrails are deterministic heuristics (regular expressions): they are conservative and
  can produce false positives (e.g. a news summary quoting "cancel orders") or miss paraphrased
  claims. Numeric traceability matches values within displayed precision; a number that
  coincidentally equals an unrelated input value passes. Numbers glued to letters such as
  `1h`/`15m` timeframes and ordinals are not treated as claims. Derived numbers (differences,
  counts not in the inputs) are rejected by design - the model must describe them qualitatively.
* Quant Researcher proposals are not numerically checked (they legitimately introduce design
  parameters such as thresholds and horizons).
* Draft contract records are immutable; their current review state is read from `ai_outputs`
  (view `ai_draft_contracts`).
* No knowledge-base retrieval yet (§18 Month 3): prior findings must be passed in by the caller.
* Single call per workflow, no tool use/agent loop (§15: assistants to defined workflows).

## 14. Acceptance checklist

| Criterion (source) | Evidence |
|---|---|
| AI outputs stored with provider/model, prompt version, timestamp, sources, explicit status (§5.4) | `test_output_and_drafts_persisted`, `test_news_analyst_produces_hypothesis_drafts` |
| Status changes only by humans; draft -> reviewed/accepted/rejected, audit-logged | `test_human_review_transitions_and_audit`, `test_non_human_reviewers_denied`, `test_cli_brief_list_review` |
| AI/system cannot escalate status, even with direct SQL | `test_database_guard_blocks_direct_escalation`, `test_escalation_keys_detected`, `test_news_analyst_guardrail_rejections` |
| AI does not invent data or citations (§5.4) | `test_citations_must_come_from_inputs`, `test_invented_numbers_and_dates_rejected`, `test_market_report_rejections`, `test_research_critic_rejections` |
| Every report number traceable to an input payload | `test_market_report_numbers_traceable_and_markdown_rendered`, `test_figures_must_resolve_to_input_values`, `test_traceable_numbers_pass` |
| Rumors not converted into verified facts (§5.4, §7) | `test_unverified_events_cannot_be_stated_as_verified`, `test_news_analyst_guardrail_rejections`, `test_market_report_rejections` |
| Impact estimates labelled hypotheses, confidence uncalibrated (§7 module 6) | `test_news_analyst_produces_hypothesis_drafts` |
| No significance claim without a defined test; nothing marked proven (§5.4, §8) | `test_significance_requires_test_and_proof_is_never_allowed`, `test_quant_researcher_rejections`, `test_research_critic_rejections` |
| Hypotheses falsifiable and measurable (§8) | `test_quant_researcher_drafts_questions_hypotheses_and_code_artifact`, `test_quant_researcher_rejections` |
| Experiment code drafted for human review, never executed (§5.4, §15) | `test_quant_researcher_drafts_questions_hypotheses_and_code_artifact`, `test_risky_code_is_flagged_only_and_never_run` |
| Critic targets leakage, confounders, multiple testing, alternative explanations (§8) | `test_research_critic_produces_ai_critique_draft`, `test_research_critic_rejections` (`_missing_checklist`) |
| No orders, no risk override, no strategy approval (§5.4, §15) | `test_forbidden_actions`, `test_risk_analyst_explains_without_changing_assessment`, `test_risk_analyst_rejections` |
| Data gaps disclosed, never filled | `test_degraded_snapshot_requires_disclosure`, `test_dry_run_template_passes_guardrails_with_no_data` |
| Structured context per §15 Claude workflow; documents treated as data | `test_rendered_context_has_all_sections_and_wraps_documents`, `test_wrapped_documents_escape_markup`, `test_news_analyst_injection_in_input_is_flagged_not_obeyed` |
| Model output schema-validated | `test_schema_validation_and_injection_detection`, `test_malformed_model_output_is_rejected_and_retained`, `test_structured_request_and_usage_captured` |
| Prompts versioned and immutable once published; all prompts saved (§18) | `test_shipped_prompts_are_published_and_unmodified`, `test_modifying_published_prompt_is_detected`, `test_deleting_published_prompt_is_detected`, `test_new_version_requires_publishing_and_lock_never_rewrites`, `test_prompt_version_content_is_immutable_in_db`, `test_unknown_prompt_version_is_refused` |
| API key only from env, clear error if absent, never logged; tokens captured; bounded retries | `test_missing_api_key_raises_clear_error`, `test_model_and_key_come_from_settings`, `test_sdk_error_wrapped_and_key_never_logged`, `test_log_redaction_of_secret_values`, `test_invalid_retry_config_rejected`, `test_structured_request_and_usage_captured` |
| No engine imports `quantlab.ai` | `tests/architecture/test_boundaries.py` |
