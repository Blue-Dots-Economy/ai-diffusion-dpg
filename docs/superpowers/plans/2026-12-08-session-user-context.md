# Session User Context Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Carry a dialler's per-call key-value pairs (`metadata.user_context`) into session state on the first turn, mapped per deployment, so campaign values reach prompts and profile creation.

**Architecture:**
- **Bridge:** validates and forwards `metadata.user_context` to Agent Core as `ProcessTurnRequest.metadata.user_context`.
- **Agent Core:** gets a second `session_bootstrap` step type, `user_context`. It is a pure, I/O-free mapper (aliases → targets, type coercion, empty values, protected targets). It runs in config order with the existing `tool` steps under the same `bootstrap_done` latch, and its writes persist through the same `write_session` path.
- **Blue Dots:** maps campaign values into new `campaign_*` session fields. `save_profile` falls back to them.

**Tech Stack:** Python 3.13, Pydantic v2, FastAPI (bridge), pytest via `uv run`.

**Spec:** `docs/superpowers/specs/2026-12-07-session-user-context-design.md` (approved 2026-12-08). Read it before starting; section numbers below (§) refer to it.

**Branches:**
- **Tasks 1–5:** code, on `feat/session-user-context`, cut from `develop`. First run `git fetch origin develop`; if the SSH key isn't loaded, cut from the local `origin/develop` and rebase later.
- **Task 6:** the kannada-v2 config, on `feat/kannada-v2-user-context`, cut from `origin/feat/blue-dots-kannada-config`. kannada-v2 exists only there. Validate it against Task 1–5 code by merging `feat/session-user-context` locally; don't push that merge.
- Never push or open PRs without Aniket's explicit approval.

## Global Constraints

- **Request field.** The field is `metadata.user_context`: a flat object. Values must be str, int, float or bool. Objects, lists and null are dropped per key (§6.1).
- **Bridge caps (defaults):** `max_keys: 32`, `max_key_length: 64`, key pattern `^[A-Za-z0-9_.-]+$`, `max_value_length: 512`. An oversize value is dropped, never truncated (§6.2).
- **Default empty values:** `["", "-", "NA", "N/A", "Not Available", "null", "None"]`, matched trimmed and case-insensitively. An empty value never writes or overrides anything (§6.3).
- **Per-key defaults:** `max_length: 200` and `type: string`. Allowed types are `string`, `int`, `bool` and `enum` (which needs `values`) (§6.3).
- **Framework-protected targets, listed in code:** `user_id`, `journey_id`, `bootstrap_done`, `current_subagent_id`, `session_ended`. To these the validator adds every field in any connector's `invocation_rules.consent_session_fields`, plus the step's `protected_targets` (§6.4).
- **Logs and metrics carry key names and reasons, never values.** Log events are `bridge.user_context` and `session_bootstrap.user_context`. The metric is `agent_core.session_bootstrap.user_context_keys_total{outcome}` with outcomes `applied`, `overridden`, `empty`, `unmapped`, `coerce_failed`, `too_long` and `protected` (§6.9).
- **Repo rules.**
  - Structured logs carry `operation`, `status` and `latency_ms` where relevant.
  - Google-style docstrings.
  - Runtime `config.py` files import only pydantic, enum, typing and `__future__`.
  - Runtime schema changes get their dev-kit mirrors in the same task (`.claude/rules/runtime-devkit-sync.md`).
- **Alias matching** lower-cases and maps `-` to `_` on both sides (§11, builder's call taken).

## Review Focus

- **Metadata as a JSON string:** `TurnInput.metadata` may arrive as a JSON-encoded string (see the agent-caller consent path, `orchestrator.py` near line 1437). user_context must still apply. → Task 5 test `test_metadata_json_string_applies`.
- **No gateway:** a deployment with only a `user_context` step and no action gateway must still apply it. Today `_run_session_bootstrap_*` returns early on `no_gateway`. → Task 5 test `test_user_context_only_without_gateway`.
- **`fetch_profile` times out or fails:** campaign values still apply, because the user_context step has no deadline. → Task 4 test `test_user_context_applies_when_tool_step_times_out`.
- **Numbers and booleans from CSVs:** a numeric value for a `string` key (a PIN-like location `560010`) becomes `"560010"`. A bool for a `string` key is `coerce_failed`. `"25"` for an `int` key becomes 25. → Task 3 test `test_coercion_table`.
- **Whitespace-only and padded values:** `"  "` is `empty`, and `" Dharwad "` is written as `"Dharwad"`. → Task 3 test `test_whitespace_values`.

---

### Task 1: Bridge extracts and forwards `user_context`

**Files:**
- Modify: `reach_layer/bridge/src/identity.py` (add the extractor beside `extract_caller_phone`)
- Modify: `reach_layer/bridge/src/translate.py:152-227` (`to_turn_request`)
- Modify: `reach_layer/bridge/src/server.py:70-80,171` (read limits from config, pass them to `to_turn_request`)
- Modify: `reach_layer/base/schema/config.py:389-412` (`BridgeChannelConfig`)
- Modify: `dev-kit/dev_kit/schemas/domain/reach_layer.py:166` (`BridgeChannelSection`), `dev-kit/dev_kit/schema.py:1594` (`BridgeChannelConfig`)
- Test: `reach_layer/bridge/tests/test_identity.py`, `reach_layer/bridge/tests/test_translate_request.py`, `dev-kit/tests/schemas/domain/test_reach_layer.py`

**Interfaces:**
- Produces:
  - `UserContextLimits` (frozen dataclass in `identity.py`) with fields `max_keys: int = 32`, `max_key_length: int = 64`, `max_value_length: int = 512`.
  - `extract_user_context(body: dict, limits: UserContextLimits) -> tuple[dict[str, str | int | float | bool], list[str]]`, which returns `(kept, dropped_key_names)` and never raises.
  - `to_turn_request(body, *, channel, user_context_limits: UserContextLimits = UserContextLimits())` adds `"metadata": {"user_context": kept}` only when `kept` is non-empty.
- Schema: `BridgeChannelConfig.user_context: BridgeUserContextConfig` with the three int fields above (`gt=0`, same defaults). The dev-kit mirrors have the same shape (Optional in the domain section).

- [ ] **Step 1: Write failing tests**

In `test_identity.py`:
```python
L = UserContextLimits()
def test_user_context_absent_is_empty(): assert extract_user_context({"metadata": {}}, L) == ({}, [])
def test_user_context_not_object_is_empty(): assert extract_user_context({"metadata": {"user_context": "x"}}, L) == ({}, [])
def test_user_context_keeps_scalars_drops_others():
    kept, dropped = extract_user_context({"metadata": {"user_context": {
        "contact_name": "Ravi", "age": 25, "ok": True, "n": None, "l": [1], "o": {"a": 1}}}}, L)
    assert kept == {"contact_name": "Ravi", "age": 25, "ok": True}
    assert sorted(dropped) == ["l", "n", "o"]
def test_user_context_bad_key_and_oversize_value_dropped():
    kept, dropped = extract_user_context({"metadata": {"user_context": {"bad key": "x", "v": "a" * 513}}}, L)
    assert kept == {} and sorted(dropped) == ["bad key", "v"]
def test_user_context_key_cap():
    uc = {f"k{i}": "x" for i in range(40)}
    kept, dropped = extract_user_context({"metadata": {"user_context": uc}}, L)
    assert len(kept) == 32 and len(dropped) == 8
```

In `test_translate_request.py`:
- `test_turn_request_carries_user_context`: a body with `user_context {"location": "Dharwad"}` gives `turn["metadata"] == {"user_context": {"location": "Dharwad"}}`.
- `test_turn_request_omits_empty_user_context`: `"metadata" not in turn`.
- `test_user_context_log_has_no_values`: use `caplog`. The `bridge.user_context` record contains the key name and not `"Dharwad"`. It is logged once for a new `call_id` and not on the second request with the same `call_id`.

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd reach_layer/bridge && uv run pytest tests/test_identity.py tests/test_translate_request.py -v`
Expected: FAIL with ImportError on `extract_user_context` / `UserContextLimits`.

- [ ] **Step 3: Implement the extractor and wire it in**

- Keys over the cap are dropped in iteration order.
- `to_turn_request` logs `bridge.user_context` (`operation="bridge.user_context"`, `status="success"`, `keys=[...]`, `dropped=[...]`) only when `_is_new_call` is true and the input was non-empty.
- `server.create_app` builds `UserContextLimits(**config.get("user_context", {}))`.
- Add `BridgeUserContextConfig` to the runtime schema and both dev-kit mirrors. Add accept/reject tests in `dev-kit/tests/schemas/domain/test_reach_layer.py`: the defaults validate, and `max_keys: 0` is rejected.

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `cd reach_layer/bridge && uv run pytest -q && cd ../../dev-kit && uv run pytest tests/schemas/domain/test_reach_layer.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add reach_layer dev-kit/dev_kit dev-kit/tests
git commit -m "feat(bridge): forward metadata.user_context to Agent Core"
```

### Task 2: Agent Core schema for the `user_context` step

**Files:**
- Modify: `agent_core/src/schema/config.py:1098-1115` (`SessionBootstrapStep`, `SessionBootstrapConfig`) and `:1227-1231` (the `MergedConfig` validator)
- Modify: `dev-kit/dev_kit/schemas/domain/agent_core.py:684-697` (mirror)
- Modify: `dev-kit/dev_kit/schemas/cross_block_validation.py:190-202` (`_session_bootstrap_rules`)
- Test: `agent_core/tests/test_schema_config.py`, `dev-kit/tests/schemas/domain/test_agent_core.py`, the dev-kit cross-block tests (whichever file already tests `_session_bootstrap_rules`; find it with `grep -rn _session_bootstrap_rules dev-kit/tests`)

**Interfaces:**
- Produces, in the runtime `config.py`:
  - `UserContextKeyConfig`: `aliases: list[str]` (min 1), `targets: list[str]` (min 1), `type: Literal["string","int","bool","enum"] = "string"`, `values: list[str] = []` (required non-empty when `type == "enum"`), `max_length: int = Field(200, gt=0)`, `scope: Literal["session","persistent"] = "session"`.
  - `ToolBootstrapStep` is today's `SessionBootstrapStep` (`type: Literal["tool"]`).
  - `UserContextBootstrapStep`: `type: Literal["user_context"]`, `keys: dict[str, UserContextKeyConfig]` (min 1), `empty_values: list[str]` (defaults to the Global Constraints list), `protected_targets: list[str] = []`.
  - `SessionBootstrapStep = Annotated[Union[ToolBootstrapStep, UserContextBootstrapStep], Field(discriminator="type")]`.
  - `FRAMEWORK_PROTECTED_TARGETS: frozenset[str]` holds the five names in Global Constraints.
- The existing read-connector check applies only to `type == "tool"` steps.

- [ ] **Step 1: Write failing tests**

In `agent_core/tests/test_schema_config.py`, use the existing minimal-config helper in that file.
- `test_user_context_step_valid`: the Blue Dots §6.3 example validates.
- `test_user_context_rejects_framework_protected_target`: a target of `bootstrap_done` raises `ValueError` matching `"protected"`.
- `test_user_context_rejects_consent_field_target`: a config whose connector declares `consent_session_fields: [user_terms]`, with a target of `user_terms`, raises.
- `test_user_context_rejects_listed_protected_target`: `protected_targets: [has_age]` with a target of `has_age` raises.
- `test_user_context_rejects_duplicate_alias`: the alias `city` under two keys raises. Comparison uses the normalised form, so `City` and `city` collide.
- `test_user_context_rejects_two_steps`: raises.
- `test_enum_requires_values`: raises.
- `test_tool_step_still_requires_read_connector`: the existing behaviour is unchanged.

In `dev-kit`:
- Mirror tests: the same valid example is accepted, and an unknown `type` is rejected.
- Cross-block: a target not in `memory_layer.state.session.schema` gives an error string containing `"is not a declared session field"`.
- Cross-block: a step `type: int` whose target is declared as `string` gives an error containing `"type"`.

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd agent_core && uv run pytest tests/test_schema_config.py -k user_context -v`
Expected: FAIL (a validation error on the unknown `type`, or the expected raises are missing).

- [ ] **Step 3: Implement the models and validators**

- The protected set is `FRAMEWORK_PROTECTED_TARGETS ∪ {f for c in connectors.read+write+identity for f in c.invocation_rules.consent_session_fields} ∪ step.protected_targets`.
- Normalise aliases with `a.strip().lower().replace("-", "_")` and store them normalised (a `field_validator`).
- Update the dev-kit mirror (lenient, same shape).
- Update `_session_bootstrap_rules`. It skips the read-connector check for non-tool steps, and checks each user_context target against the session schema: name exists, and the declared type matches (`string→string`, `int→int`, `bool→string|enum` is not allowed, so `bool` must target a declared `bool`/`string`; follow whatever types the memory schema supports, which are `enum`, `string`, `int` and `list`, and reject a mismatch). For `scope: persistent`, check against `state.persistent` fields instead.
- `dev-kit/dev_kit/schema.py` keeps `session_bootstrap: Optional[dict]`, so no change is needed there. Confirm with `grep -n session_bootstrap dev-kit/dev_kit/schema.py`.

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `cd agent_core && uv run pytest tests/test_schema_config.py tests/test_session_bootstrap.py -q && cd ../dev-kit && uv run pytest tests/schemas -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add agent_core/src/schema/config.py agent_core/tests dev-kit
git commit -m "feat(agent_core): user_context session_bootstrap step schema"
```

### Task 3: Pure mapper `apply_user_context`

**Files:**
- Create: `agent_core/src/session_context.py`
- Test: `agent_core/tests/test_session_context.py`

**Interfaces:**
- Consumes: the validated step dict from Task 2. The keys are already normalised, and `empty_values` is present.
- Produces:
  - `UserContextStep` (frozen dataclass), built by `UserContextStep.from_config(step: dict, protected: frozenset[str]) -> UserContextStep`.
  - `UserContextOutcome` (frozen dataclass): `writes: list[tuple[str, str, Any]]` as `(scope, target, value)`, plus `applied: list[str]`, `overridden: list[str]` (canonical keys) and `dropped: dict[str, str]` (incoming key or canonical key → reason).
  - `apply_user_context(step: UserContextStep, incoming: dict, session: dict) -> UserContextOutcome`. Pure: it never mutates `session` and never raises.
  - `OUTCOMES: tuple[str, ...] = ("applied", "overridden", "empty", "unmapped", "coerce_failed", "too_long", "protected")`.

- [ ] **Step 1: Write failing tests**

```python
def test_alias_maps_to_targets():          # contact_name → name → campaign_name
def test_alias_normalisation():            # "Contact-Name" matches alias contact_name
def test_first_alias_wins_on_collision():  # incoming {full_name: A, contact_name: B}, aliases [contact_name, full_name] → B
def test_empty_values_never_write():       # "Not Available", "na", "" → dropped reason "empty", no write
def test_whitespace_values():              # "  " → empty; " Dharwad " → "Dharwad"
def test_unmapped_dropped():               # source_uuid → dropped "unmapped"
def test_too_long_dropped():               # 201 chars with default max_length → "too_long"
def test_coercion_table():                 # string←560010 → "560010"; string←True → coerce_failed;
                                           # int←"25" → 25; int←"twenty" → coerce_failed;
                                           # enum←"Male" with values [male,female] → "male" (case-insensitive match, canonical spelling);
                                           # enum←"x" → coerce_failed; bool←"yes"/"true"/1 → True, bool←"maybe" → coerce_failed
def test_overridden_when_target_has_value(): # session {campaign_location: "Hubli"} → canonical "location" in overridden and applied
def test_protected_target_never_written(): # protected={"user_terms"} and a key targeting it → dropped "protected" (defence in depth; config also rejects)
def test_scope_carried_in_writes():        # scope persistent → ("persistent", target, value)
def test_non_dict_incoming_is_noop():      # None, "x" → empty outcome
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd agent_core && uv run pytest tests/test_session_context.py -v`
Expected: FAIL with ModuleNotFoundError.

- [ ] **Step 3: Implement `session_context.py`**

- Add a module docstring stating its role (Agent Core, session bootstrap).
- Order of checks per incoming key: normalise the key → look up the alias (else `unmapped`) → strip and check empty (else `empty`) → length (else `too_long`) → coerce (else `coerce_failed`) → protected (else `protected`).
- One value is written to every target of its canonical key.
- A key is "overridden" when any of its targets already holds a non-empty value in `session`.

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `cd agent_core && uv run pytest tests/test_session_context.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add agent_core/src/session_context.py agent_core/tests/test_session_context.py
git commit -m "feat(agent_core): pure user_context mapper"
```

### Task 4: `SessionBootstrap` runs `user_context` steps in config order

**Files:**
- Modify: `agent_core/src/session_bootstrap.py` (`from_config`, `run_sync`, `run_async`, `_apply`)
- Test: `agent_core/tests/test_session_bootstrap.py`

**Interfaces:**
- Consumes: `UserContextStep` and `apply_user_context` from Task 3.
- Produces:
  - `SessionBootstrap.from_config(config, policies, shape=None)` now builds a list of `BootstrapStep | UserContextStep`, in config order. The `protected` set is computed the same way as in Task 2, from the same merged config.
  - `run_sync(bundle, *, execute, check_consent, write_session, apply_tool_results, user_context: dict | None = None, write_persistent: Callable[[str, Any], None] | None = None)`.
  - `run_async(...)` takes the same two new keyword arguments, with `write_persistent` awaitable.
  - `outcomes` gains the key `"user_context"` → `"ok"`, or `"skipped"` when the input was empty.
  - `SessionBootstrap.has_tool_steps: bool` (property), used by Task 5.

- [ ] **Step 1: Write failing tests**

- `test_user_context_after_tool_overrides_same_target` (sync and async, parametrised):
  - Setup: a stubbed `fetch_profile` returns `session_values {stored_location: "Hubli"}`. The step maps `location → stored_location`, and the incoming value is `"Dharwad"`.
  - Expect: `bundle.session["stored_location"] == "Dharwad"`, and `write_session` was called with it last.
- `test_user_context_before_tool_loses`: the step order is reversed, so the result is `"Hubli"`.
- `test_user_context_applies_when_tool_step_times_out`: async. The tool step sleeps past `timeout_ms`, and the user_context values are still written.
- `test_user_context_skipped_when_empty`: `outcomes["user_context"] == "skipped"` and there are no writes.
- `test_user_context_persistent_scope_uses_write_persistent`.
- `test_user_context_log_and_metric_have_no_values`: use `caplog`. The `session_bootstrap.user_context` record has `applied`, `overridden` and `dropped`, and no value strings. The counter is called with `{"outcome": ...}` only.
- `test_latch_blocks_second_run`: the existing latch test, extended. A second call with different user_context writes nothing.

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd agent_core && uv run pytest tests/test_session_bootstrap.py -k user_context -v`
Expected: FAIL (unexpected keyword `user_context`).

- [ ] **Step 3: Implement**

- **Sync path:** in the step loop, handle a user_context step inline, outside the deadline. Fold its session writes into `writes`, and apply them to `bundle.session` immediately so later steps see them.
- **Async path:** tool steps still run concurrently. In the existing "apply in config order" loop, a user_context step is applied at its index.
- **Persistent writes:** go through `write_persistent` after the session writes. Log a failure (`session_bootstrap.persist_error`) and never raise.
- **Logging:** emit `session_bootstrap.user_context` once (`operation="session_bootstrap.user_context"`) and increment the counter per outcome.

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `cd agent_core && uv run pytest tests/test_session_bootstrap.py -q`
Expected: all pass, including the pre-existing tests.

- [ ] **Step 5: Commit**

```bash
git add agent_core/src/session_bootstrap.py agent_core/tests/test_session_bootstrap.py
git commit -m "feat(agent_core): run user_context bootstrap steps in config order"
```

### Task 5: Orchestrator threads `metadata.user_context` into the bootstrap

**Files:**
- Modify: `agent_core/src/orchestrator.py`:
  - `:1354` sync call site, inside `process_turn(turn_input)`
  - `:2383-2450` `_run_session_bootstrap_sync/_async`
  - `:4730` stream call site
- Test: `agent_core/tests/test_orchestrator.py` (reuse that file's existing bootstrap fixtures; `grep -n bootstrap tests/test_orchestrator.py`)

**Interfaces:**
- Consumes: the Task 4 `run_sync/run_async` keyword arguments and `has_tool_steps`.
- Produces:
  - `_run_session_bootstrap_sync(bundle, session_id, user_id, user_context: dict | None = None)`, and the same for `_async`.
  - A module-level helper `_user_context_of(turn_input) -> dict` that reads `turn_input.metadata` (a dict, a JSON string, or None) and returns the `user_context` dict or `{}`. It never raises.

- [ ] **Step 1: Write failing tests**

- `test_first_turn_applies_user_context` (sync and stream): a `TurnInput.metadata {"user_context": {"contact_name": "Ravi"}}` puts `campaign_name == "Ravi"` in the session written to the memory stub.
- `test_second_turn_ignores_user_context`: turn 2 with a different name leaves `"Ravi"`.
- `test_metadata_json_string_applies`: `metadata='{"user_context": {"contact_name": "Ravi"}}'`.
- `test_user_context_only_without_gateway`: a config with only a user_context step and no gateway still writes `campaign_name`, and `bootstrap_done` is set.
- `test_caller_value_wins_at_save_profile`: the session has `campaign_name: "Ravi"` and the NLU writes `name: "Ravi Kumar"`. The resolved `save_profile` params use `"Ravi Kumar"`. Use the existing `session_only_params` resolution in `manager_agent.py:92`; no new code is expected, this test pins it.

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd agent_core && uv run pytest tests/test_orchestrator.py -k user_context -v`
Expected: FAIL.

- [ ] **Step 3: Implement**

- Pass `_user_context_of(turn_input)` from both call sites.
- In both runners, skip the `no_gateway` early return when `not self._bootstrap.has_tool_steps`. When there is no gateway, pass `execute` as a stub that is never called.
- Pass `write_persistent` as a lambda over `_write_memory_sync/_async(..., "persistent", k, v)`.

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `cd agent_core && uv run pytest -q`
Expected: the full agent_core suite passes and coverage stays at or above 70% (`uv run pytest --cov=src -q | tail -3`).

- [ ] **Step 5: Commit**

```bash
git add agent_core/src/orchestrator.py agent_core/tests/test_orchestrator.py
git commit -m "feat(agent_core): apply metadata.user_context on the first turn"
```

### Task 6: kannada-v2 mapping, memory schema, `save_profile` fallbacks

**Branch:** `feat/kannada-v2-user-context`, cut from `origin/feat/blue-dots-kannada-config` (see Branches).

**Files:**
- Modify: `dev-kit/configs/blue-dots-kannada-v2/agent_core.yaml:89-93` (`session_bootstrap`)
- Modify: `dev-kit/configs/blue-dots-kannada-v2/memory_layer.yaml` (session schema)
- Modify: `dev-kit/configs/blue-dots-kannada-v2/agent_core.yaml`, the `save_profile` `session_only_params` (find it with `grep -n "session_only_params" -A14`)
- Test: `agent_core/tests/test_blue_dots_dialogue_act_config.py` (or a new `test_blue_dots_kannada_user_context_config.py` next to it)

**Interfaces:**
- Consumes: the Task 2 schema. A local merge of `feat/session-user-context` is needed to run the tests.

- [ ] **Step 1: Write the failing config test**

`test_kannada_v2_user_context_mapping`: load the merged kannada-v2 config with the loader the other `test_blue_dots_*_config.py` files use, then assert:
- the steps are `[tool fetch_profile, user_context]`, in that order;
- the keys are `name`, `location`, `notes` and `campaign_id`, with targets `campaign_name`, `campaign_location`, `campaign_notes` and `campaign_id`;
- `protected_targets ⊇ {has_age, fetch_error, profile_item_id, acting_as_user_id}`;
- `save_profile` has `name: [name, campaign_name, stored_name]` and `location: [location, campaign_location, stored_location]`;
- the memory schema declares all four `campaign_*` fields as `string`.

- [ ] **Step 2: Run it and confirm it fails**

Run: `cd agent_core && uv run pytest tests/test_blue_dots_kannada_user_context_config.py -v`
Expected: FAIL.

- [ ] **Step 3: Edit the three config spots** using the exact YAML in spec §6.3 and §6.7. Set `notes.max_length: 300` and add the `protected_targets` list above. Don't touch `update_profile`, `stored_*` or any prompt; prompt use is Plan 2.

- [ ] **Step 4: Validate**

Run:
- `cd agent_core && uv run pytest tests/test_blue_dots_kannada_user_context_config.py tests/test_schema_config.py -q`
- the dev-kit cross-block check against kannada-v2: `cd dev-kit && uv run pytest tests -q -k "cross_block or kannada"`

Expected: all pass, with no `is not a declared session field` errors.

- [ ] **Step 5: Commit**

```bash
git add dev-kit/configs/blue-dots-kannada-v2 agent_core/tests/test_blue_dots_kannada_user_context_config.py
git commit -m "feat(blue-dots-kannada-v2): map campaign user_context into campaign_* fields"
```

## Out of this plan

- **Plan 2:** kannada-v2 prompt and routing changes so the bot uses `campaign_name` / `campaign_location` (§10 Q4).
- **Docs:** the "columns your campaign CSV should use" page (§7). File it as a docs ticket after Plan 1 merges.
