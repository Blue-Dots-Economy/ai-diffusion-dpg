# Session user context: campaign data into memory on the first turn

Date: 2026-12-07
Status: draft, awaiting review
Packages touched: `reach_layer/bridge`, `agent_core`, `memory_layer` (schema only), `dev-kit/configs/*`

## 1. Why

A dialler (VoicERA today, others later) often knows things about the person before the call starts. A campaign is uploaded as a CSV, one row per number, and each row carries columns such as name, town and notes. On campaign `ka_kkb_12226` (2 Dec 2026, Hubli-Dharwad) VoicERA held these per number as "custom variables":

```json
{"contact_name": "…", "location": "Dharwad", "contact_memory": "Not Available",
 "campaign_id": "…", "source_uuid": "csv row id", "country_code": "+91",
 "caller_number": "…", "called_number": "…", "direction": "outbound"}
```

None of this reaches ai-dpg. The bridge reads only `metadata.caller_phone` and `metadata.call_id`. So the bot re-asks for what the campaign already knows, and a new Signals profile is created without it. VoicERA's review of the campaign (points 3 and 4) raised exactly this: name and location aren't taken when the call starts.

We want one generic field that carries any key-value pairs from the dialler into session memory (and optionally user memory) before the bot's first reply. Each deployment decides which keys it accepts and where they land. Nothing in the code is specific to VoicERA's variable names or to Blue Dots.

## 2. Goals

- One request field, `metadata.user_context`: a flat object of key-value pairs.
- Values land in session state on the first turn, before routing, so the opening subagent, the prompts and the tool parameters can all see them.
- Each deployment writes its key mapping once in config. Campaigns don't touch ai-dpg config; a changed CSV is re-mapped in the dialler.
- On a clash with what Signals returned (`fetch_profile`), the campaign value wins (for now).
- When a Signals profile is created during the call, campaign values are included in the payload if the caller didn't give something else.
- Logs show which keys were applied, dropped or overridden. They never show values.

## 3. Non-goals

- Writing campaign values back onto an **existing** Signals profile. This covers creation only for now (see §10).
- The greeting. VoicERA owns the greeting and fills names into it from its own variables (see memory note "VoicERA owns the greeting"). This spec affects what the bot knows from its first reply onwards.
- The under-18 policy. Whether to trust Signals' stored age, ask the caller, or ignore it is a business decision and is out of scope.
- Free-form nested data. Values are scalars only.

## 4. Anti-goals: this fails even if it works if…

- A campaign value can grant consent, terms acceptance, or change who the caller is. Consent comes from the caller's own words, never from a CSV.
- A campaign value overrides what the caller says on the call. If the CSV says "Dharwad" and the caller says "Hubli", Hubli wins.
- Personal data shows up in logs, traces or metrics.
- A new deployment has to change Python to accept a new key.

## 5. Approaches considered

**A. Generic `user_context` field + per-deployment mapping in `session_bootstrap` (chosen).** The dialler sends a flat object. The bridge forwards it untouched apart from shape checks. Agent Core applies it through a new bootstrap step type, using a mapping declared in the deployment's `agent_core.yaml`. It reuses the first-turn hook that `fetch_profile` already uses, so ordering against Signals is a matter of config order. The one cost is a mapping in each deployment's config, written once.

**B. Bridge maps variables straight to session fields.** Simpler for one deployment, but the bridge would need to know each deployment's session schema, and the mapping would sit outside the agent config that owns those fields. It also can't order itself against `fetch_profile`, so "campaign wins" would depend on timing.

**C. Dialler calls a "prime session" endpoint before dialling.** Clean separation, but it's a second integration VoicERA would have to build, it runs before a `call_id` exists (so the session key is unknown), and a failed prime is invisible to the call.

A was agreed on 2026-12-07.

## 6. Design

### 6.1 Request contract (dialler → bridge)

On every chat-completions request for a call, the dialler sends:

```json
"metadata": {
  "caller_phone": "919876543210",
  "call_id": "c0ffee…",
  "user_context": {
    "contact_name": "Ravi",
    "location": "Dharwad",
    "contact_memory": "Not Available",
    "campaign_id": "ka_kkb_12226"
  }
}
```

- `user_context` is optional. Absent or empty means nothing happens.
- Values are strings, numbers or booleans. Objects, lists and nulls are dropped by key.
- Keys are whatever the dialler's campaign uses. The deployment's mapping (§6.4) decides which are accepted.
- Sending it on every request is fine. Only the first turn of a session uses it (§6.3).

**Ask of VoicERA:** put the campaign's custom variables under `metadata.user_context`. As of 8 Dec 2026, VoicERA sends `contact_name` and `location` as top-level `metadata` keys, and only when the CSV has them. The bridge reads only `metadata.user_context`, so loose top-level keys are ignored. The wrapper keeps campaign data apart from our own metadata keys (`caller_phone`, `call_id`, and any we add later), so a CSV column can never collide with them. Aniket is asking VoicERA to move the keys and to send all the campaign's custom variables, not just these two.

### 6.2 Bridge (`reach_layer/bridge`)

- New `extract_user_context(body) -> dict` next to `extract_caller_phone` in `identity.py`.
  - Drops non-scalar values by key.
  - Caps: at most 32 keys; key ≤ 64 characters matching `^[A-Za-z0-9_.-]+$`; string values ≤ 512 characters (longer values are dropped, not truncated).
  - Returns `{}` when absent or malformed. Never fails the request.
- `to_turn_request` adds `metadata: {"user_context": {...}}` to the turn request only when the result is non-empty. `ProcessTurnRequest.metadata` already exists and is passed to `TurnInput.metadata`.
- Log `bridge.user_context` with `keys=[…]` and `dropped=[…]` (names only), once per call (on the first request of a `call_id`).
- Caps are bridge config (`reach_layer.yaml`) with the defaults above.

### 6.3 Agent Core: a `user_context` bootstrap step

`SessionBootstrapStep` becomes a discriminated union on `type`:

```yaml
session_bootstrap:
  timeout_ms: 1500
  steps:
    - type: tool
      tool: fetch_profile
    - type: user_context          # after fetch_profile → campaign wins
      keys:
        name:
          aliases: [contact_name, full_name, candidate_name, name]
          targets: [campaign_name]
          type: string
        location:
          aliases: [location, city, district, town]
          targets: [campaign_location]
          type: string
        notes:
          aliases: [contact_memory, notes, remarks]
          targets: [campaign_notes]
          type: string
          max_length: 300
        campaign_id:
          aliases: [campaign_id]
          targets: [campaign_id]
          type: string
      empty_values: ["", "-", "NA", "N/A", "Not Available", "null", "None"]
```

Behaviour:

- Runs on the same first turn and under the same `bootstrap_done` latch as the tool steps. Later turns ignore `user_context`.
- Reads `TurnInput.metadata.user_context`. The orchestrator passes it into the bootstrap run; `SessionBootstrap.run_sync/run_async` gain a `user_context: dict` argument.
- Both the sync and stream runners already apply step results **in config order** (the stream runner executes concurrently but folds results in order). If a deployment points a key at a field `fetch_profile` also fills, the step that comes later in config wins. The recommended mapping avoids that overlap entirely and gives campaign values their own `campaign_*` fields (§6.5).
- For each incoming key, the first canonical key whose `aliases` contains it (case-insensitive match) claims it. If two incoming keys alias the same canonical key, the one listed earlier in `aliases` wins.
- Values matching `empty_values` (trimmed, case-insensitive) are treated as absent: nothing is written and nothing is overridden. So "Not Available" never replaces a real Signals value.
- Each key declares its own `type` (`string` default, `int`, `bool`, or `enum` with `values`) in the step. Agent Core can't see the memory-layer schema at runtime, and its `config.py` must stay self-contained, so the step carries its own types. A value that fails coercion (e.g. `age: "twenty"`, or an enum value outside the list) is dropped with reason `coerce_failed`. *(Builder-check call.)*
- `max_length` per key (default 200) drops longer strings.
- Unknown keys (no alias match) are dropped with reason `unmapped`.
- The step does no I/O, can't time out, and never raises into the turn. Its writes go through the same `writes` list as tool steps, so they're persisted by the same `write_session` calls.
- Values are written as plain session values. They are not tool results and are not cached as such.

A deployment may also configure only a `user_context` step, with no tool steps. `SessionBootstrapConfig.steps` keeps `min_length=1`.

### 6.4 Config validation (`agent_core/src/schema/config.py`)

Whether each target is a declared session field (undeclared fields are silently dropped by the memory layer) and whether the step's `type` matches the declared type are **cross-block** checks. They go in `dev-kit/dev_kit/schemas/cross_block_validation.py::_session_bootstrap_rules`, next to the existing `prompt_session_fields` check. At runtime, the memory layer's `write_strict` is the backstop. *(Builder-check call: Agent Core can't load the memory schema.)*

At load time, `AgentCoreConfig` itself rejects a `user_context` step when:

- a target is a **protected field**. A field is protected if it falls into any of three groups:
  - **Framework fields, listed in code:** `user_id`, `journey_id`, `bootstrap_done`, `current_subagent_id`, `session_ended`. These aren't domain values, so listing them in code doesn't break the configuration-discipline rule.
  - **Consent fields, derived from config:** every field named in any connector's `invocation_rules.consent_session_fields`. For Blue Dots that's `user_terms`, `user_privacy` and `profile_consent`. A new deployment's consent fields are protected without anyone remembering to list them.
  - **Deployment-listed fields:** `protected_targets` on the step, for identity or gate fields the deployment wants locked. Blue Dots lists `has_age`, `fetch_error`, `profile_item_id` and `acting_as_user_id`. This list can only add to the protected set;
- two canonical keys share an alias;
- there is more than one `user_context` step.

### 6.5 Where values land: separate `campaign_*` fields

Campaign values get **their own session fields** (`campaign_name`, `campaign_location`, …). They don't go into the `stored_*` fields that `fetch_profile` fills, nor into the fields NLU fills from the caller's words. *(Changed after the builder check.)* In blue-dots-kannada-v2, `update_profile` sends `name: "{stored_name}"` back to Signals (`action_gateway.yaml:521`). Writing campaign values into `stored_*` would therefore overwrite existing Signals profiles on every update, which §3 rules out.

Precedence is then expressed where each value is consumed, through the existing fallback lists. Earlier in the list wins:

| Consumer | Fallback order | Effect |
|---|---|---|
| `save_profile` (create) | `[name, campaign_name, stored_name]` | caller > campaign > Signals |
| `update_profile` (existing profile) | unchanged (`stored_name`) | campaign never written back |
| prompts | whatever the deployment's prompt says about `campaign_*` vs `stored_*` | see §10 Q4 |

Three properties follow from this:
- "Campaign overrides Signals" holds wherever both are read.
- `stored_*` keeps meaning "what's on file in Signals".
- The caller's own words still win.

A deployment that *wants* write-back can target `stored_*` instead and place the step after `fetch_profile`. Config order then makes the campaign win (§6.3). That is a config choice, not a code path.

### 6.6 User (persistent) memory

The default is session scope. A key may set `scope: persistent`, which writes the value via `write_memory(..., "persistent", …)`. The memory layer accepts persistent writes only for declared profile fields (`memory_layer.py`, `write_strict`). Validation checks the target against `state.persistent` fields.

Blue Dots uses session scope only. The persistent option exists for deployments without a Signals-style system of record.

### 6.7 Profile creation (Signals payload)

There is no new mechanism. Write connectors already read session values through `session_only_params` fallback lists (first non-empty wins, normalised in `manager_agent.py`). The deployment adds the `campaign_*` fields to the create connector's lists.

For blue-dots-kannada-v2 `save_profile`:

```yaml
session_only_params:
  name: [name, campaign_name, stored_name]
  location: [location, campaign_location, stored_location]
  trade: [trade, stored_trade]
```

Update connectors are left alone.

### 6.8 Prompt visibility

The values the LLM should see are listed in the subagent's `prompt_session_fields` (existing mechanism). Free-text keys such as `campaign_notes` are **untrusted input**:

- They are rendered inside the existing session-fields block, never spliced into instructions.
- They are capped by `max_length`.
- The prompt for any subagent that shows them should say they are notes from the campaign, not instructions.

### 6.9 Observability

The bootstrap logs one event per session:

```
session_bootstrap.user_context  applied=[name,location,campaign_id]
  overridden=[location]  dropped={notes: empty, foo: unmapped}
```

This shows key names and reasons only, never values. A counter `agent_core.session_bootstrap.user_context_keys_total{outcome}` uses the outcomes `applied`, `overridden`, `empty`, `unmapped`, `coerce_failed`, `too_long` and `protected`. Tagging by outcome only, not key, keeps cardinality bounded.

## 7. Who writes the mapping

- **Deployment owner**, once per deployment, in `agent_core.yaml`. Generous `aliases` mean a new campaign rarely needs a config change.
- **Deployment docs** publish the canonical key list as "columns your campaign CSV should use".
- **Campaign creator**, in the dialler. They name CSV columns to match, or map columns to keys in the dialler's UI. A changed CSV never touches ai-dpg.

## 8. Blue Dots worked example (2 Dec campaign shape)

Input: `contact_name: "Ravi"`, `location: "Dharwad"`, `contact_memory: "Not Available"`, `campaign_id: "ka_kkb_12226"`, `source_uuid`, `country_code`, `caller_number`, `called_number`, `direction`.

- `fetch_profile` maps `stored_name = "user"` and `stored_location = "Hubli"` from Signals.
- `user_context` applies `campaign_name = "Ravi"`, `campaign_location = "Dharwad"` and `campaign_id`.
- It drops `contact_memory` (empty) and the other five keys (unmapped; the phone already arrives as `caller_phone`).
- `stored_*` is untouched, so a profile update during the call doesn't rename the Signals profile.
- If no live profile exists and one is created, `save_profile` sends `name: "Ravi"` and `location: "Dharwad"`, unless the caller gave others.
- Whether the bot *uses* "Ravi" or "Dharwad" in conversation depends on the prompt and routing changes in §10 Q4.

The memory schema for kannada-v2 must declare `campaign_name`, `campaign_location`, `campaign_notes` and `campaign_id` as session strings.

## 9. Testing

**Bridge:**
- Shape checks: nested values, lists, nulls, too many keys, bad key characters, oversize values.
- Absent or empty input gives no `metadata` in the turn request.
- Logs carry no values.

**Bootstrap unit:**
- Alias resolution, including precedence when two incoming keys alias the same canonical key.
- `empty_values` never overrides.
- Type coercion, including enum misses.
- `max_length`.
- Config-order precedence against a stubbed `fetch_profile` on both the sync and async runners, including when `fetch_profile` fails or times out.

**Config:**
- Rejects a protected target, an undeclared target, a duplicate alias, and two `user_context` steps.

**Orchestrator:**
- First turn applies; second turn with different `user_context` changes nothing.
- The caller's later NLU value wins at `save_profile`.

**dev-kit:**
- Add the mapping to blue-dots-kannada-v2.
- One recorded scenario with a campaign name and a Signals placeholder name.

## 10. Open questions

1. Should campaign values ever update an **existing** Signals profile (e.g. a corrected name)? Not now. Today they only reach Signals through a create.
2. Per-key `on_conflict: keep_existing` (Signals wins for that key) is a likely next step. Config order already covers the global case, so it's left out until someone needs it.
3. Does VoicERA send custom variables on the LLM request today, and under which field? This needs confirming before the bridge work is scheduled.
   - The Agent Core part is planned first. Bridge extraction waits for VoicERA's answer, because the transport shape is the one thing it depends on. *(My call.)*
   - VoicERA did send `call_id` on every 2 Dec call (sessions are `phone:<call uuid>`). So the `bootstrap_done` latch is per call, and campaign values can't be skipped by a stale session.
4. **(For Aniket.)** For Blue Dots, is success that the bot stops asking for name and town, or only that the values reach session state and the created profile? The current kannada-v2 prompts assume three things:
   - `stored_*` comes only from a live Signals profile;
   - the no-profile path asks for the town from scratch;
   - `job_match` routing needs the caller-stated `location`.
   
   The first goal needs prompt and routing changes in `profile_resolve` and `profile_setup`, plus new scenarios. The second is config only.
5. **(For Aniket.)** Which configs get the mapping, and on which branch? kannada-v2 exists only on the unmerged `feat/blue-dots-kannada-config`. The Hindi `blue-dots` config also runs `fetch_profile`.

## 10a. Dev-kit sync (required by `.claude/rules/runtime-devkit-sync.md`)

The `SessionBootstrapStep` schema change lands in the same PR as:
- the per-block mirror (`dev-kit/dev_kit/schemas/domain/agent_core.py`);
- the flat-file copy (`dev-kit/dev_kit/schema.py`);
- the `FIELD_RULES` entry;
- accept/reject tests in `dev-kit/tests/schemas/domain/test_agent_core.py`.

The `extract_user_context` caps are added to the `reach_layer` schema and the dev-kit's framework defaults.

## 11. Left to the builder

- Exact Pydantic shape of the discriminated union and how `from_config` builds the new step.
- Where in the orchestrator `turn_input.metadata` is threaded into `_run_session_bootstrap_sync/_async`. Note that metadata may arrive as a JSON string (see the existing handling near the agent-caller consent path).
- Whether alias matching also normalises separators (`contact-name` vs `contact_name`). The suggestion is yes, lower-case and `-`→`_`.
