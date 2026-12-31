"""
Domain schemas for agent_core block.

Each class corresponds to a top-level section the LLM writes via update_config.
Phase prompts inject the relevant subset (see phase→section mapping in design doc).
"""
from __future__ import annotations
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator, model_validator

from dev_kit.schemas.enums import (
    ANTHROPIC_MODELS, OPENAI_MODELS, OLLAMA_MODELS, GOOGLE_MODELS,
    ChatModelField, LanguageField, ProviderField,
    SpecialHandler, RoutingOperator, InternalRoute,
)


# -- agent_core.agent (language phase) ---------------------------------------

class FeaturesSection(BaseModel):
    """Per-deployment chat-provider feature toggles.

    None means "use the provider's intrinsic capability." A bool tightens the
    effective feature for this deployment. Cannot widen — chat_provider factory
    rejects True against a False capability.

    Mirrors agent_core/src/schema/config.py FeaturesConfig including the
    null-coercion validator: when YAML's `agent.features:` block has all
    sub-keys commented out, it parses as None. Without this coercion, the
    field would fail validation on a config the runtime accepts.
    """
    model_config = ConfigDict(extra="forbid")
    prompt_cache: Optional[bool] = None
    streaming: Optional[bool] = None
    image_input: Optional[bool] = None


def _coerce_null_features(value):
    """Treat features=None (YAML empty mapping) as the default FeaturesSection."""
    if value is None:
        return FeaturesSection()
    return value


class TerminationShortCircuitConfig(BaseModel):
    """Agent.termination_short_circuit — NLU short-circuits when confident.

    Mirrors agent_core/src/schema/config.py TerminationShortCircuitConfig.
    Cuts the goodbye turn down to NLU + translation when confidence
    crosses the threshold.
    """
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)


class CurrentQuestionConfig(BaseModel):
    """Agent.current_question — feature toggle for current-question tracking."""
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True


class RecentToolExchangesConfig(BaseModel):
    """Agent.recent_tool_exchanges — bounds last-N tool exchanges in context."""
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    max_exchanges: int = Field(default=3, ge=0, le=20)


class AgentSection(BaseModel):
    """LLM model selection + retry/timeout policy. Required: provider, primary_model, fallback_model."""
    model_config = ConfigDict(extra="forbid")

    provider: ProviderField = "anthropic"
    primary_model: ChatModelField = Field(..., description="Primary LLM (must match provider)")
    fallback_model: ChatModelField = Field(..., description="Fallback LLM (must match provider, must differ from primary)")
    features: FeaturesSection = Field(default_factory=FeaturesSection)
    timeout_ms: int = Field(default=10000, gt=0, le=60000)
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    retry_attempts: int = Field(default=2, ge=0, le=5)
    retry_backoff_seconds: list[float] = Field(default_factory=lambda: [0, 0.5, 1.0])
    max_tool_rounds: int = Field(default=3, ge=1, le=20)
    ask_for_consent: bool = False
    consent_prompt: str = ""
    prompt_session_fields: list[str] = Field(default_factory=list)
    history_turns: int = Field(default=2, ge=0)
    state_fields: list[str] = Field(default_factory=list)
    predispatch_timeout_ms: int = Field(default=1500, gt=0)

    # Optional sub-blocks mirrored from runtime AgentConfig. Blue Dots declares
    # termination_short_circuit; current_question and recent_tool_exchanges
    # are framework-defaulted but accepted here for round-trip parity.
    termination_short_circuit: Optional[TerminationShortCircuitConfig] = None
    current_question: Optional[CurrentQuestionConfig] = None
    recent_tool_exchanges: Optional[RecentToolExchangesConfig] = None

    # Pydantic 2 field validator: coerce YAML's empty mapping (None) to default FeaturesSection.
    # Null-coercion: YAML's empty mapping `features:` parses as None.
    # Mirror runtime behaviour so domain configs with commented-out features
    # don't fail validation.
    _coerce_features = field_validator("features", mode="before")(
        classmethod(lambda cls, v: _coerce_null_features(v))
    )

    @model_validator(mode="after")
    def primary_fallback_must_differ(self) -> "AgentSection":
        """Reject identical primary/fallback model IDs — fallback exists to handle primary failures."""
        if self.primary_model == self.fallback_model:
            raise ValueError(
                "primary_model and fallback_model must be different — fallback exists "
                "to handle primary failures, using the same model defeats the purpose"
            )
        return self

    @model_validator(mode="after")
    def models_must_match_provider(self) -> "AgentSection":
        """Reject configs where primary or fallback model isn't in the chosen provider's model list."""
        if self.provider == "anthropic":
            valid = ANTHROPIC_MODELS
        elif self.provider == "openai":
            valid = OPENAI_MODELS
        elif self.provider == "ollama":
            valid = OLLAMA_MODELS
        elif self.provider == "google":
            valid = GOOGLE_MODELS
        else:
            valid = []
        if self.primary_model not in valid:
            raise ValueError(
                f"primary_model {self.primary_model!r} is not valid for provider "
                f"{self.provider!r}. Valid options: {valid}"
            )
        if self.fallback_model not in valid:
            raise ValueError(
                f"fallback_model {self.fallback_model!r} is not valid for provider "
                f"{self.provider!r}. Valid options: {valid}"
            )
        return self




# -- agent_core.preprocessing (language phase) -------------------------------

def _validate_helper_provider_model(provider: Optional[str], model: str) -> None:
    """If a helper provider is set, its model must be in that provider's list.

    When provider is None the helper inherits agent.provider — no per-helper
    validation here (cross-section validation is out of scope; spec section 6.2).
    """
    if provider is None:
        # Still verify model is in the union of known models — caught by ChatModelField AfterValidator.
        return
    
    if provider == "anthropic":
        valid = ANTHROPIC_MODELS
    elif provider == "openai":
        valid = OPENAI_MODELS
    elif provider == "ollama":
        valid = OLLAMA_MODELS
    elif provider == "google":
        valid = GOOGLE_MODELS
    else:
        valid = []

    if model not in valid:
        raise ValueError(
            f"model {model!r} is not valid for provider {provider!r}. Valid options: {valid}"
        )


class LanguageNormalisationSection(BaseModel):
    """Language detection / normalisation helper config. provider=None inherits agent.provider.

    `model` defaults to "" — the runtime LanguageNormalisationConfig accepts
    an empty model (the helper inherits agent.primary_model in that case),
    so existing domain configs that omit the field round-trip cleanly.

    Set `enabled: false` to skip the leading LLM call; the main LLM will mirror
    the user's language via a system-prompt directive instead (#313).
    """
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    provider: Optional[ProviderField] = None   # None → inherit agent.provider at runtime
    model: str = ""   # empty allowed — helper inherits agent.primary_model at runtime
    default_language: LanguageField
    supported_languages: list[LanguageField] = Field(..., min_length=1)
    min_detection_tokens: int = Field(default=3, gt=0)
    transliteration: bool = True
    code_switching: bool = True

    @model_validator(mode="after")
    def model_must_match_helper_provider(self) -> "LanguageNormalisationSection":
        """When provider is set and model is non-empty, model must be in that provider's list."""
        if self.model:
            _validate_helper_provider_model(self.provider, self.model)
        return self


_DIALOGUE_ACTS: tuple[str, ...] = (
    "affirm", "deny", "acknowledge", "provide_info", "correct", "select",
    "ask", "request_change", "repeat", "hold", "close", "other",
)


class NLUSlotConfig(BaseModel):
    """One caller-stated value the dialogue-act NLU extracts (NLU dialogue-acts spec §7.1)."""
    model_config = ConfigDict(extra="forbid")
    type: Literal["string", "int", "enum"] = "string"
    values: list[str] = Field(default_factory=list)
    min: Optional[int] = None
    max: Optional[int] = None
    normalise: Optional[Literal["title", "lower"]] = None
    accept_when_pending: list[str] = Field(default_factory=list)
    description: str = ""
    examples: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> "NLUSlotConfig":
        """Enum slots need values; int bounds must be ordered."""
        if self.type == "enum" and not self.values:
            raise ValueError("enum slot needs values")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("slot min must be <= max")
        return self


class NLUExampleConfig(BaseModel):
    """A few-shot example rendered into the static NLU prompt."""
    model_config = ConfigDict(extra="forbid")
    pending: str = ""
    caller: str
    out: dict[str, Any]


class ActIntentRuleConfig(BaseModel):
    """(acts, pending, relation, topic) → routing intent (spec §6.4)."""
    model_config = ConfigDict(extra="forbid")
    acts: list[str] = Field(default_factory=list)
    pending: Optional[str] = None
    relation: Optional[Literal["answers_pending", "answers_other", "new_topic", "unrelated", "unclear"]] = None
    topic: Optional[str] = None
    intent: str
    gated: bool = False

    @field_validator("acts")
    @classmethod
    def _known_acts(cls, value: list[str]) -> list[str]:
        """Reject acts outside the framework list."""
        bad = [a for a in value if a not in _DIALOGUE_ACTS]
        if bad:
            raise ValueError(f"unknown act(s) {bad}; allowed: {list(_DIALOGUE_ACTS)}")
        return value


class TerminationGateItem(BaseModel):
    """Either a pending id or a routing condition (spec §6.7)."""
    model_config = ConfigDict(extra="forbid")
    pending: Optional[str] = None
    field: Optional[str] = None
    operator: Optional[RoutingOperator] = None
    value: Any = None

    @model_validator(mode="after")
    def _one_form(self) -> "TerminationGateItem":
        """Exactly one of ``pending`` or ``field``+``operator``."""
        has_pending = self.pending is not None
        has_cond = self.field is not None and self.operator is not None
        if has_pending == has_cond:
            raise ValueError("termination_gate item needs exactly one of 'pending' or 'field'+'operator'")
        return self


class TerminationGateConfig(BaseModel):
    """Conditions under which a gated act-intent row may fire."""
    model_config = ConfigDict(extra="forbid")
    any_of: list[TerminationGateItem] = Field(default_factory=list)


class OffTrackConfig(BaseModel):
    """Consecutive off-track turns before routing to recovery (spec §6.6)."""
    model_config = ConfigDict(extra="forbid")
    threshold: int = Field(default=3, ge=1)
    intent: str = "off_track"


class NLUProcessorSection(BaseModel):
    """Dialogue-act NLU helper config. provider=None inherits agent.provider."""
    model_config = ConfigDict(extra="forbid")
    provider: Optional[ProviderField] = None   # None → inherit agent.provider at runtime
    model: str = ""   # empty allowed — helper inherits agent.primary_model at runtime
    user_state_confidence_threshold: float = Field(default=0.4, ge=0.0, le=1.0)
    signal_intents: dict[str, str] = Field(default_factory=dict)
    log_raw_response: bool = False   # opt-in raw NLU response log; off by default (PII)
    timeout_ms: int = Field(default=2500, gt=0)
    retry_attempts: int = Field(default=2, ge=1)
    history_turns: int = Field(default=2, ge=0)
    topics: list[str] = Field(default_factory=list)
    signals: list[str] = Field(default_factory=list)
    slots: dict[str, NLUSlotConfig] = Field(default_factory=dict)
    known_fields: list[str] = Field(default_factory=list)
    examples: list[NLUExampleConfig] = Field(default_factory=list)
    act_intents: list[ActIntentRuleConfig] = Field(default_factory=list)
    termination_gate: TerminationGateConfig = Field(default_factory=TerminationGateConfig)
    # Mirrors agent_core/src/schema/config.py.
    abandons_offered_acts: list[str] = Field(default_factory=list)
    off_track: OffTrackConfig = Field(default_factory=OffTrackConfig)
    temperature: Optional[float] = Field(None, ge=0, le=2)
    strict_output: bool = True

    @model_validator(mode="after")
    def model_must_match_helper_provider(self) -> "NLUProcessorSection":
        """When provider is set and model is non-empty, model must be in that provider's list."""
        if self.model:
            _validate_helper_provider_model(self.provider, self.model)
        return self


class PreprocessingSection(BaseModel):
    """Container for the language_normalisation + nlu_processor helpers."""
    model_config = ConfigDict(extra="forbid")
    language_normalisation: LanguageNormalisationSection
    nlu_processor: NLUProcessorSection


# -- agent_core.conversation (language, trust, memory phases) ----------------

class UserStateDefinition(BaseModel):
    """One state in the conversation user-state model (e.g., 'fog', 'orientation')."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., min_length=1)
    signals: list[str] = Field(default_factory=list)
    guidance: str = ""


class UserStateModel(BaseModel):
    """Conversational-agent user-state model.

    Invariant when fully configured: `default_state` references an `id` in
    `states`. Enforced ONLY once `states` is non-empty — see
    `default_must_be_in_states` below.
    """
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    default_state: str = ""
    states: list[UserStateDefinition] = Field(default_factory=list)

    @model_validator(mode="after")
    def default_must_be_in_states(self) -> "UserStateModel":
        """When the model is fully populated, default_state must be a declared id.

        The dev-kit's predetermined cascade flips `enabled=True` on tier
        completion for companion-style agents, but `states` and
        `default_state` are populated only later in the user_state phase. If
        this validator fired during that gap, every `update_config` write to
        `conversation.*` (e.g. `consent_message`) in language/memory/trust
        phases would be rejected — exactly the loop the GoGuide chat hit.

        We deliberately keep the check lenient at chat time:

        - `enabled=False`                      → no constraint (vacuous OK)
        - `enabled=True`, `states=[]`          → partial draft, accept it
        - `enabled=True`, `states=[...]`       → enforce `default_state in states`

        Strict deploy-time enforcement happens against the runtime schema in
        the pre-deploy dry-run (see `renderer.runtime_validate`).
        """
        if not self.enabled:
            return self
        if not self.states:
            # Partial draft — user_state phase has not populated `states` yet.
            return self
        ids = {s.id for s in self.states}
        if not self.default_state or self.default_state not in ids:
            raise ValueError(
                f"default_state '{self.default_state}' must be one of declared states: {sorted(ids)}"
            )
        return self


class SessionEndEvalConfig(BaseModel):
    """Conversation.session_end_eval — opt-in session-end LLM signal (GH-137).

    Mirrors runtime SessionEndEvalConfig. fail_action is validated but not
    yet dispatched at runtime.
    """
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    prompt: str = ""
    subagents: List[str] = Field(default_factory=list)
    fail_action: str = "none"


class ConversationSection(BaseModel):
    """All conversation-level messages + optional user_state_model."""
    model_config = ConfigDict(extra="forbid")
    blocked_message: str = Field(..., min_length=1)
    escalation_message: str = Field(..., min_length=1)
    output_blocked_message: str = Field(..., min_length=1)
    unknown_intent_message: str = ""
    termination_message: str = ""
    consent_message: str = ""
    consent_decline_ack: str = ""
    profile_complete_message: str = ""
    returning_user_greeting: str = ""
    unsupported_language_message: str = ""
    user_state_model: Optional[UserStateModel] = None
    session_end_eval: Optional[SessionEndEvalConfig] = None


# -- agent_core.channels (language, reach phases) ----------------------------

class OutputLanguageContract(BaseModel):
    """Mirrors runtime OutputLanguageContract 1:1 (Spec D §3)."""
    model_config = ConfigDict(extra="forbid")
    script: Literal["devanagari", "latin", "any"] = "any"
    numbers: Literal["words", "digits"] = "digits"
    rules: List[str] = Field(default_factory=list)


class OutputGuardConfig(BaseModel):
    """Mirrors runtime OutputGuardConfig 1:1 (Spec D §5)."""
    model_config = ConfigDict(extra="forbid")
    rewrite_digits: bool = False
    strip_markdown: bool = False
    count_foreign_script: bool = False


class OutputContractConfig(BaseModel):
    """Mirrors runtime OutputContractConfig 1:1 (Spec D §3)."""
    model_config = ConfigDict(extra="forbid")
    default_language: str = Field(min_length=1)
    languages: Dict[str, OutputLanguageContract] = Field(min_length=1)
    guard: OutputGuardConfig = Field(default_factory=OutputGuardConfig)

    @model_validator(mode="after")
    def _default_declared(self) -> "OutputContractConfig":
        if self.default_language not in self.languages:
            raise ValueError(f"output_contract.default_language '{self.default_language}' "
                             f"is not in languages {sorted(self.languages)}")
        return self


class ShapingCondition(BaseModel):
    """Mirrors runtime ShapingCondition 1:1 (Spec D §4.1)."""
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1)
    operator: Literal["eq", "not_eq", "in", "lt", "gt", "contains"]
    value: Any = None


class ShapingSort(BaseModel):
    """Mirrors runtime ShapingSort 1:1."""
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1)
    order: Literal["asc", "desc"] = "asc"


class SpokenFieldConfig(BaseModel):
    """Mirrors runtime SpokenFieldConfig 1:1."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    format: Literal["range_thousands", "amount"]
    from_: List[str] = Field(alias="from", min_length=1, max_length=2)
    unit: Literal["none", "per_month", "per_task", "per_day"] = "none"


class ResultShapingConfig(BaseModel):
    """Mirrors runtime ResultShapingConfig 1:1 (Spec D §4)."""
    model_config = ConfigDict(extra="forbid")
    list_key: str = ""
    drop_when: List[ShapingCondition] = Field(default_factory=list)
    sort: List[ShapingSort] = Field(default_factory=list)
    spoken: Dict[str, SpokenFieldConfig] = Field(default_factory=dict)
    strip_numbers_in: List[str] = Field(default_factory=list)


class SilenceTriggerConfig(BaseModel):
    """Mirrors runtime SilenceTriggerConfig 1:1."""
    model_config = ConfigDict(extra="forbid")
    silence_ms: int = Field(default=0, ge=0)


class MaxWaitCeilingConfig(BaseModel):
    """Mirrors runtime MaxWaitCeilingConfig 1:1."""
    model_config = ConfigDict(extra="forbid")
    max_wait_ms: int = Field(default=0, ge=0)


class InterruptionConfig(BaseModel):
    """Mirrors runtime InterruptionConfig 1:1."""
    model_config = ConfigDict(extra="forbid")
    on_new_input: Literal["abort_and_fold", "replace"] = "abort_and_fold"
    on_disconnect: Literal["abort", "continue"] = "abort"
    drain_max_ms: int = Field(default=3000, ge=0)


class FoldConfig(BaseModel):
    """Mirrors runtime FoldConfig 1:1."""
    model_config = ConfigDict(extra="forbid")
    max_segments: int = Field(default=3, ge=0)


class CarryoverConfig(BaseModel):
    """Mirrors runtime CarryoverConfig 1:1."""
    model_config = ConfigDict(extra="forbid")
    max_age_ms: int = Field(default=60000, ge=0)
    undelivered_note: str = ""


class TurnAssemblerConfig(BaseModel):
    """TurnAssembler policy stack — silence trigger + max-wait ceiling.

    Sub-fields now use strict Pydantic classes that mirror the runtime
    exactly. Previously each was typed ``dict``, which silently
    accepted wrong keys and only failed at boot.
    """
    model_config = ConfigDict(extra="forbid")
    silence_trigger: SilenceTriggerConfig = Field(default_factory=SilenceTriggerConfig)
    max_wait_ceiling: MaxWaitCeilingConfig = Field(default_factory=MaxWaitCeilingConfig)
    interruption: InterruptionConfig = Field(default_factory=InterruptionConfig)
    fold: FoldConfig = Field(default_factory=FoldConfig)
    carryover: CarryoverConfig = Field(default_factory=CarryoverConfig)
    session_idle_ttl_ms: int = Field(default=1_800_000, ge=0)


class ChannelEntry(BaseModel):
    """One channel-specific entry under agent_core.channels (web/voice/cli)."""
    model_config = ConfigDict(extra="forbid")
    system_prompt_suffix: str = ""
    output_contract: Optional[OutputContractConfig] = None
    turn_assembler: Optional[TurnAssemblerConfig] = None
    terminal_word: Optional[str] = None
    max_tokens: Optional[int] = Field(default=None, gt=0)


class ChannelsSection(BaseModel):
    """agent_core.channels — at most one entry per channel type."""
    model_config = ConfigDict(extra="forbid")
    web: Optional[ChannelEntry] = None
    voice: Optional[ChannelEntry] = None
    cli: Optional[ChannelEntry] = None
    mcp: Optional[ChannelEntry] = None
    # Bridge: the OpenAI chat-completions channel (reach_layer/bridge).
    bridge: Optional[ChannelEntry] = None


# -- agent_core.connectors (knowledge, tools phases) -------------------------

class InvocationSafety(BaseModel):
    """GH-176 safety contract: data the LLM must never present or speak aloud."""
    model_config = ConfigDict(extra="forbid")
    never_present: list[str] = Field(default_factory=list)
    never_speak: list[str] = Field(default_factory=list)


class InvocationRules(BaseModel):
    """LLM invocation contract for one connector.

    The first six fields are LLM-authored (call_when, required_before_calling,
    must_not_substitute, on_empty, on_failure, bridge_line). The remaining
    GH-176 presentation-contract fields (exception_no_call, ranking_order,
    presentation_limit, refinement_loop_max, safety) are hand-authored by
    the operator in the YAML — the LLM phase prompt does not ask for them.
    Spec accepts them so existing Blue Dots-style configs round-trip cleanly.
    Runtime accepts empty defaults on all fields.
    """
    model_config = ConfigDict(extra="forbid")
    call_when: str = ""
    required_before_calling: list[str] = Field(default_factory=list)
    must_not_substitute: str = ""
    max_calls_per_turn: Optional[int] = None
    grounded_params: Union[List[str], Dict[str, List[str]]] = Field(default_factory=list)
    session_only_params: Dict[str, List[str]] = Field(default_factory=dict)
    """Params the model may not supply: param -> session keys. Mirrors the runtime schema."""
    consent_session_fields: list[str] = Field(default_factory=list)
    """Session fields that must all be true before the tool runs. Mirrors the runtime schema."""
    on_empty: str = ""
    on_failure: str = ""
    bridge_line: str = ""
    # GH-176 presentation contract (hand-authored, not LLM-generated)
    exception_no_call: str = ""
    ranking_order: list[str] = Field(default_factory=list)
    presentation_limit: Optional[int] = Field(default=None, gt=0)
    refinement_loop_max: Optional[int] = Field(default=None, gt=0)
    safety: InvocationSafety = Field(default_factory=InvocationSafety)


class InputSchema(BaseModel):
    """JSON-Schema-shaped description of a connector's input.

    Mirrors the runtime ``InputSchema`` at
    ``agent_core/src/schema/config.py`` 1:1. The runtime enforces
    ``extra="forbid"`` and rejects anything that isn't a JSON Schema
    of shape ``{type, properties, required}`` — most commonly with
    ``type="object"`` and ``properties`` keyed by parameter name.
    Earlier this mirror used ``dict[str, Any]``, which silently
    accepted wrong shapes (e.g. ``{'query': {'type': 'string'}}``
    instead of ``{'type': 'object', 'properties': {'query': {...}}}``)
    and the runtime crashed on boot with
    ``connectors.internal.0.input_schema.query Extra inputs are not
    permitted``. Tightening the mirror catches that drift at chat
    time rather than at deploy.
    """
    model_config = ConfigDict(extra="forbid")
    type: str = "object"
    properties: dict[str, dict[str, Any]] = Field(default_factory=dict)
    required: list[str] = Field(default_factory=list)
    additionalProperties: bool = False


class ToolCacheConfig(BaseModel):
    """Per-connector tool-result cache rule. Mirrors the runtime ``ToolCacheConfig``."""
    model_config = ConfigDict(extra="forbid")
    scope: Literal["session", "user"]
    ttl_seconds: int = Field(..., gt=0)
    keep: list[str] = Field(default_factory=list)
    vary_on: list[str] = Field(default_factory=list)


class ConnectorDef(BaseModel):
    """External tool/connector exposed to the LLM (REST API, identity, write actions).

    description and invocation_rules are optional — the runtime ConnectorDef
    defaults description="" and invocation_rules=InvocationRules() when omitted.
    External read-only tools (like a public weather API) often skip both.
    """
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1)
    description: str = ""
    input_schema: InputSchema = Field(default_factory=InputSchema)
    invocation_rules: InvocationRules = Field(default_factory=InvocationRules)
    cache: Optional[ToolCacheConfig] = None
    result_shaping: Optional[ResultShapingConfig] = None
    invalidates: list[str] = Field(default_factory=list)


class InternalConnectorDef(ConnectorDef):
    """Routes to an internal block (e.g. knowledge_retrieval → knowledge_engine)."""
    route: InternalRoute = InternalRoute.knowledge_engine


class ConnectorsSection(BaseModel):
    """agent_core.connectors — internal/read/write/identity connector lists."""
    model_config = ConfigDict(extra="forbid")
    internal: list[InternalConnectorDef] = Field(default_factory=list)
    read: list[ConnectorDef] = Field(default_factory=list)
    write: list[ConnectorDef] = Field(default_factory=list)
    identity: list[ConnectorDef] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_cache_rules(self) -> "ConnectorsSection":
        """Mirror the runtime ``ConnectorsConfig._check_cache_rules``.

        Internal connectors inherit ``cache``/``invalidates`` from
        ``ConnectorDef`` here, but the runtime ``InternalConnectorDef`` has no
        such fields (extra="forbid"), so they are rejected as misplaced.

        Returns:
            The validated section.

        Raises:
            ValueError: If cache/invalidates is misplaced or an invalidates
                target is not a read connector.
        """
        read_names = {c.name for c in self.read}
        for group_name in ("write", "identity", "internal"):
            for c in getattr(self, group_name):
                if c.cache is not None:
                    raise ValueError(f"connector '{c.name}': cache is only allowed on read connectors")
        for group_name in ("read", "identity", "internal"):
            for c in getattr(self, group_name):
                if c.invalidates:
                    raise ValueError(f"connector '{c.name}': invalidates is only allowed on write connectors")
        for c in self.write:
            for target in c.invalidates:
                if target not in read_names:
                    raise ValueError(f"connector '{c.name}': invalidates unknown read connector '{target}'")
        return self


class ToolResultsSection(BaseModel):
    """agent_core.tool_results — global limits for tool-result persistence."""
    model_config = ConfigDict(extra="forbid")
    max_user_ttl_seconds: int = Field(default=86400, gt=0)


class ToolBootstrapStepModel(BaseModel):
    """One deterministic first-turn read-tool step (mirrors runtime ``ToolBootstrapStep``)."""
    model_config = ConfigDict(extra="forbid")
    type: Literal["tool"]
    tool: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    requires_consent: bool = False


class UserContextKeyModel(BaseModel):
    """Mapping for one ``metadata.user_context`` key (mirrors runtime ``UserContextKeyConfig``)."""
    model_config = ConfigDict(extra="forbid")
    aliases: list[str] = Field(min_length=1)
    targets: list[str] = Field(min_length=1)
    type: Literal["string", "int", "enum"] = "string"
    values: list[str] = Field(default_factory=list)
    max_length: int = Field(default=200, gt=0)
    scope: Literal["session", "persistent"] = "session"

    @field_validator("aliases")
    @classmethod
    def _normalise_aliases(cls, v: list[str]) -> list[str]:
        """Normalise aliases (strip, lower-case, ``-`` to ``_``) and drop duplicates."""
        out: list[str] = []
        for a in v:
            n = a.strip().lower().replace("-", "_")
            if not n:
                raise ValueError("alias must not be empty")
            if n not in out:
                out.append(n)
        return out

    @model_validator(mode="after")
    def _enum_needs_values(self) -> "UserContextKeyModel":
        """Require a non-empty ``values`` list for enum keys."""
        if self.type == "enum" and not self.values:
            raise ValueError("type='enum' requires a non-empty 'values' list")
        return self


class UserContextStepModel(BaseModel):
    """Per-call user_context step (mirrors runtime ``UserContextBootstrapStep``)."""
    model_config = ConfigDict(extra="forbid")
    type: Literal["user_context"]
    keys: dict[str, UserContextKeyModel] = Field(min_length=1)
    empty_values: list[str] = Field(
        default_factory=lambda: ["", "-", "NA", "N/A", "Not Available", "null", "None"])
    protected_targets: list[str] = Field(default_factory=list)


SessionBootstrapStepModel = Annotated[
    Union[ToolBootstrapStepModel, UserContextStepModel], Field(discriminator="type")
]


class SessionBootstrapSection(BaseModel):
    """agent_core.session_bootstrap — steps run inline on the first turn."""
    model_config = ConfigDict(extra="forbid")
    timeout_ms: int = Field(default=1500, gt=0)
    steps: list[SessionBootstrapStepModel] = Field(min_length=1)


class MemoryToolField(BaseModel):
    """One field the framework ``remember`` tool may store."""
    model_config = ConfigDict(extra="forbid")
    scope: Literal["session", "persistent"]
    description: str = ""
    grounded_in: list[str] = Field(default_factory=list)


class MemoryToolSection(BaseModel):
    """agent_core.memory_tool — the framework ``remember`` tool."""
    model_config = ConfigDict(extra="forbid")
    name: str = "remember"
    fields: dict[str, MemoryToolField] = Field(..., min_length=1)


# -- agent_core.agent_workflow (workflow phase) ------------------------------

class RoutingCondition(BaseModel):
    """Typed condition on a routing rule. Mirrors agent_core's runtime RoutingCondition."""
    model_config = ConfigDict(extra="forbid")
    field: str = Field(..., min_length=1)
    operator: RoutingOperator
    value: Any = None


class RoutingRule(BaseModel):
    """One routing rule on a subagent or in global_routing — fires on a matched intent."""
    model_config = ConfigDict(extra="forbid")
    intent: str = Field(..., min_length=1)
    next_subagent_id: str = Field(..., min_length=1)
    conditions: list[RoutingCondition] = Field(default_factory=list)
    session_writes: dict[str, Any] = Field(default_factory=dict)
    clear_tool_exchanges: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def session_writes_must_be_scalars(self) -> "RoutingRule":
        """Runtime workflow_loader rejects non-scalar session_writes values.

        Mirrors agent_core/src/workflow_loader.py: each value must be a
        scalar (str, int, float, bool, None) — dict/list values cause a
        ConfigurationError at startup.
        """
        for key, val in self.session_writes.items():
            if isinstance(val, (dict, list)):
                raise ValueError(
                    f"session_writes[{key!r}] must be a scalar "
                    f"(str/int/float/bool/None), got {type(val).__name__}: {val!r}"
                )
        return self


class OptionsFromConfig(BaseModel):
    """Where a pending question's offered options come from (a cached tool)."""
    model_config = ConfigDict(extra="forbid")
    tool: str
    fields: list[str] = Field(min_length=1)
    id_field: str


class PendingQuestionConfig(BaseModel):
    """What a subagent may be waiting for (NLU dialogue-acts spec §7.2)."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    expects: str = ""
    when: list[RoutingCondition] = Field(default_factory=list)
    options_from: Optional[OptionsFromConfig] = None
    resolves_to: Optional[str] = None

    @model_validator(mode="after")
    def _resolves_needs_options(self) -> "PendingQuestionConfig":
        """``resolves_to`` is only meaningful with ``options_from``."""
        if self.resolves_to and self.options_from is None:
            raise ValueError("resolves_to requires options_from")
        return self


class PredispatchArg(BaseModel):
    """One argument binding for a pre-dispatched tool call (Spec E §3.2). Mirrors runtime."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: Optional[Literal["session", "literal"]] = Field(default=None, alias="from")
    key: Optional[str] = None
    value: Any = None
    template: Optional[str] = None
    normalise: Optional[Union[str, Dict[str, Any]]] = None
    reject: Optional[str] = None

    @model_validator(mode="after")
    def _one_source(self) -> "PredispatchArg":
        if (self.from_ is None) == (self.template is None):
            raise ValueError("predispatch arg needs exactly one of 'from' or 'template'")
        if self.from_ == "session" and not self.key:
            raise ValueError("predispatch arg 'from: session' needs 'key'")
        if self.from_ == "literal" and self.value is None:
            raise ValueError("predispatch arg 'from: literal' needs 'value'")
        if self.template is not None and not self.template.strip():
            raise ValueError("predispatch arg 'template' must be non-empty")
        if self.from_ == "literal" and self.key is not None:
            raise ValueError("predispatch arg 'from: literal' must not set 'key'")
        if self.from_ == "session" and self.value is not None:
            raise ValueError("predispatch arg 'from: session' must not set 'value'")
        if self.template is not None and (self.key is not None or self.value is not None):
            raise ValueError("predispatch arg 'template' must not set 'key' or 'value'")
        return self


class PredispatchRule(BaseModel):
    """Run a tool before the main LLM when NLU + session determine it (Spec E §3). Mirrors runtime."""
    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1)
    enabled: Optional[bool] = None
    on_intent: list[str] = Field(default_factory=list)
    when: list[RoutingCondition] = Field(default_factory=list)
    unless_fresh: bool = False
    args: dict[str, PredispatchArg] = Field(default_factory=dict)


class PredispatchTablesSection(RootModel[Dict[str, Union[Dict[str, str], List[str]]]]):
    """agent_core.predispatch_tables — name -> {raw: canonical} map or list of placeholder strings."""


class SubAgent(BaseModel):
    """One subagent in the workflow graph.

    Runtime workflow_loader.py requires opening_phrase for ALL subagents
    (terminal and non-terminal alike — adopted-state callbacks always
    need a phrase to emit on entry).
    """
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = ""
    is_start: bool = False
    is_terminal: bool = False
    special_handler: Optional[SpecialHandler] = None
    tools: list[str] = Field(default_factory=list)
    system_prompt: str = Field(..., min_length=1)
    opening_phrase: str = Field(..., min_length=1)   # required for all subagents
    routing: list[RoutingRule] = Field(default_factory=list)
    pending: list[PendingQuestionConfig] = Field(default_factory=list)
    # Mirrors runtime SubAgentConfig: spoken verbatim on the first turn when
    # every fixed_opening_requires field is in session and the turn had no entities.
    fixed_opening: str = ""
    fixed_opening_requires: list[str] = Field(default_factory=list)
    fixed_opening_prefix: str = ""
    fixed_opening_prefix_requires: list[str] = Field(default_factory=list)
    fixed_opening_prefix_unless: list[str] = Field(default_factory=list)
    fixed_opening_when_told: bool = False
    fixed_opening_on_entry: bool = False
    fixed_opening_skip_if: list[str] = Field(default_factory=list)
    predispatch: list[PredispatchRule] = Field(default_factory=list)
    # opening_phrase non-empty enforced by Field(..., min_length=1) above —
    # runtime requires it for ALL subagents (adopted-state callbacks).


class AgentWorkflowSection(BaseModel):
    """Top-level workflow definition: subagents, routing, fallback. 3 cross-field validators enforce graph integrity."""
    model_config = ConfigDict(extra="forbid")
    # workflow_id allows hyphens — runtime workflow_loader does not enforce a
    # pattern beyond non-empty (e.g. youth-schemes-agent uses hyphens).
    workflow_id: str = Field(..., min_length=1, pattern=r"^[a-z][a-z0-9_-]*$")
    version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    # agent_system_prompt min_length=1 — runtime accepts any non-empty string.
    agent_system_prompt: str = Field(..., min_length=1)
    subagents: list[SubAgent] = Field(..., min_length=1)
    global_tools: list[str] = Field(default_factory=list)
    global_routing: list[RoutingRule] = Field(default_factory=list)
    default_fallback_subagent_id: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def fallback_must_be_declared(self) -> "AgentWorkflowSection":
        """default_fallback_subagent_id must reference a declared subagent id."""
        ids = {s.id for s in self.subagents}
        if self.default_fallback_subagent_id not in ids:
            raise ValueError(
                f"default_fallback_subagent_id '{self.default_fallback_subagent_id}' "
                f"is not a declared subagent id. Declared: {sorted(ids)}"
            )
        return self

    @model_validator(mode="after")
    def routing_targets_must_be_declared(self) -> "AgentWorkflowSection":
        """Every next_subagent_id (in subagent.routing or global_routing) must reference a declared subagent."""
        ids = {s.id for s in self.subagents}
        for sa in self.subagents:
            for rule in sa.routing:
                if rule.next_subagent_id not in ids:
                    raise ValueError(
                        f"Subagent '{sa.id}' routing intent '{rule.intent}' targets "
                        f"unknown subagent '{rule.next_subagent_id}'. Declared: {sorted(ids)}"
                    )
        for rule in self.global_routing:
            if rule.next_subagent_id not in ids:
                raise ValueError(
                    f"global_routing intent '{rule.intent}' targets unknown subagent "
                    f"'{rule.next_subagent_id}'"
                )
        return self

    @model_validator(mode="after")
    def exactly_one_start_subagent(self) -> "AgentWorkflowSection":
        """Exactly one subagent must have is_start=True (entry point of the workflow)."""
        starts = [s for s in self.subagents if s.is_start]
        if len(starts) != 1:
            raise ValueError(
                f"Exactly one subagent must have is_start=true (got {len(starts)})"
            )
        return self


# -- agent_core.entity_to_profile_field (memory phase) -----------------------

class EntityToProfileFieldSection(BaseModel):
    """Open map: entity_name → profile_field_name."""
    model_config = ConfigDict(extra="allow")  # open map by design


# -- agent_core.hitl (language phase) ----------------------------------------

class HitlSection(BaseModel):
    """HiTL handoff section — `response_message` is what the agent says when escalating."""
    model_config = ConfigDict(extra="forbid")
    response_message: str = Field(..., min_length=1)


# -- agent_core.identity / agent_core.handoff --------------------------------

class IdentitySection(BaseModel):
    """agent_core.identity — mirrors runtime ``IdentityConfig``. YAML-authored, not wizard-authored, in v1."""
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    kind: Literal["ai_assistant"] = "ai_assistant"
    operator: str = Field(min_length=1)
    disclosure: str = Field(min_length=1)
    human_handoff: Literal["none", "request"] = "none"
    no_handoff_line: str = Field(min_length=1)


class HandoffLinesSection(BaseModel):
    """Spoken handoff outcome lines (mirrors runtime ``HandoffLines``)."""
    model_config = ConfigDict(extra="forbid")
    delivered: str = Field(min_length=1)
    failed: str = Field(min_length=1)
    already: str = Field(min_length=1)


class HandoffSection(BaseModel):
    """agent_core.handoff — mirrors runtime ``HandoffConfig``. YAML-authored, not wizard-authored, in v1."""
    model_config = ConfigDict(extra="forbid")
    lines: HandoffLinesSection
    summary_turns: int = Field(default=6, ge=1, le=20)


# -- agent_core.reach_layer (top-level default turn-assembler) ---------------

class ReachLayerDefaultsSection(BaseModel):
    """agent_core.reach_layer — fallback turn-assembler for channels without one.

    Mirrors runtime ReachLayerDefaultsConfig. Lives at the top level of
    agent_core.yaml intentionally — Agent Core reads these as defaults
    when a channel does not declare its own turn_assembler block.
    """
    model_config = ConfigDict(extra="forbid")
    turn_assembler: Optional[TurnAssemblerConfig] = None


# -- agent_core.observability (observability phase) --------------------------

class ObservabilitySection(BaseModel):
    """agent_core.observability — domain identifier (slug pattern).

    The pattern accepts both ``-`` and ``_`` separators so the mirror does
    not reject values produced by ``derived_fields.slug()`` (underscore-
    based) OR by the project-creation slug in ``app.py:_slugify`` (hyphen-
    based). The runtime ``ObservabilityConfig.domain`` field has no
    pattern constraint at all (``agent_core/src/schema/config.py``), so
    the only reason this regex exists is to keep the LLM from writing
    obvious junk values (capitalised names, spaces, etc.).
    """
    model_config = ConfigDict(extra="forbid")
    domain: str = Field(..., min_length=1, pattern=r"^[a-z][a-z0-9_-]*$")


class EntityPersistenceConfig(BaseModel):
    """Mirrors runtime EntityPersistenceConfig — where NLU entities are written."""

    model_config = ConfigDict(extra="forbid")
    scope: str = "persistent"
