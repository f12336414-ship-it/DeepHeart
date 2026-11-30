"""Budget-tracked LangChain / structured-output model client factory."""

from __future__ import annotations

import json
import os
from threading import Lock
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import LLMResult
from pydantic import BaseModel, ValidationError

from deepheart.runtime.sandbox import ToolBlockedError

from .gateway import _Endpoint, _gateway_timeout
from .model_router import (
    MAX_ASSISTANT_MODEL_CANDIDATES,
    BudgetLimit,
    ModelRequest,
    ModelRouter,
    ModelSpend,
    TokenUsage,
)


def _sdk_transport_timeout(error: BaseException) -> bool:
    from httpx import ConnectTimeout, ReadTimeout
    from openai import APITimeoutError

    # LangChain and OpenAI may each wrap the underlying connect/read error.
    cause: BaseException | None = error
    while isinstance(cause, APITimeoutError):
        cause = cause.__cause__
    if isinstance(cause, (ConnectTimeout, ReadTimeout)):
        return True
    try:
        from httpx2 import ConnectTimeout as ConnectTimeoutV2, ReadTimeout as ReadTimeoutV2
    except ImportError:
        return False
    return isinstance(cause, (ConnectTimeoutV2, ReadTimeoutV2))


class _ModelBudgetCallback(BaseCallbackHandler):
    raise_error = True

    def __init__(self, spend: ModelSpend) -> None:
        self._spend = spend
        self._gate = Lock()
        self._sequence = 0
        self._reservations: dict[UUID, str] = {}

    def on_chat_model_start(self, serialized, messages, *, run_id: UUID, **kwargs) -> None:
        spend = self._spend
        with self._gate:
            self._sequence += 1
            identity = [spend.operation_id, "chat", spend.spec.id, self._sequence]
            if spend.invocation_id is not None:
                identity.append(spend.invocation_id)
            request_id = json.dumps(identity)
            reservation = spend.router.budget.reserve(
                request_id, spend.spec, spend.spec.upper_bound(spend.spec.max_output_tokens),
            )
            if not reservation.created:
                raise BudgetLimit("Model invocation already has a durable reservation")
            self._reservations[run_id] = request_id

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs) -> None:
        with self._gate:
            request_id = self._reservations.pop(run_id, None)
        for generation in response.generations:
            for candidate in generation:
                usage = getattr(getattr(candidate, "message", None), "usage_metadata", None)
                if request_id is not None and usage:
                    amounts = TokenUsage(
                        usage["input_tokens"], usage["output_tokens"],
                        (usage.get("input_token_details") or {}).get("cache_read", 0),
                    )
                    self._spend.router.budget.settle(request_id, amounts)
                    return

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs) -> None:
        from openai import APIStatusError, RateLimitError

        with self._gate:
            request_id = self._reservations.pop(run_id, None)
        status = error.status_code if isinstance(error, APIStatusError) else getattr(error, "status_code", None)
        if request_id is not None and (isinstance(error, RateLimitError) or status in {400, 401, 403, 404, 422, 429}):
            self._spend.router.budget.release(request_id)
        if isinstance(error, RateLimitError) or status == 429:
            self._spend.router.note_rate_limit(self._spend.spec.id)
        elif request_id is not None and (
            _sdk_transport_timeout(error) or (isinstance(error, APIStatusError) and error.status_code == 504)
        ):
            self._spend.router.note_timeout(self._spend.spec.id)


def configured_model(
    *, fast: bool = False, routing: ModelRequest | None = None, router: ModelRouter | None = None,
) -> BaseChatModel:
    model_name, spend = assistant_model_selection(fast=fast, routing=routing, router=router)
    return _init_model(model_name, spend)


def assistant_model_selection(
    *, fast: bool = False, routing: ModelRequest | None = None, router: ModelRouter | None = None,
) -> tuple[str, ModelSpend | None]:
    spend = router.prepare(routing, protocol="internal") if router is not None and routing is not None else None
    model_name = spend.spec.name if spend else (
        os.getenv("DEEPHEART_FAST_MODEL" if fast else "DEEPHEART_ASSISTANT_MODEL") or os.getenv("DEEPHEART_CODEX_MODEL")
    )
    if not model_name:
        raise ToolBlockedError("Configure DEEPHEART_FAST_MODEL/DEEPHEART_ASSISTANT_MODEL or DEEPHEART_CODEX_MODEL")
    return model_name, spend


def register_readonly_harness(model_name: str) -> None:
    from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, register_harness_profile

    register_harness_profile(
        f"openai:{model_name}",
        HarnessProfile(
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
            excluded_tools={"execute"},
        ),
    )


def _init_model(model_name: str, spend: ModelSpend | None, *, queue_intake: bool = False) -> BaseChatModel:
    from httpx import Timeout
    from langchain.chat_models import init_chat_model
    from openai import DefaultAsyncHttpxClient, DefaultHttpxClient

    endpoint = _Endpoint.from_environment()
    chat_intake = (
        queue_intake and spend is not None and {"structured", "intake_chat_completions"} <= spend.spec.capabilities
    )
    timeout = Timeout(60, connect=_gateway_timeout("DEEPHEART_MODEL_CONNECT_TIMEOUT", 60),
                      read=_gateway_timeout("DEEPHEART_MODEL_FIRST_BYTE_TIMEOUT", 60))
    register_readonly_harness(model_name)
    return init_chat_model(
        model_name, api_key=endpoint.api_key, base_url=endpoint.url.geturl(), timeout=timeout,
        model_provider="openai", use_responses_api=not chat_intake, max_retries=0, store=False,
        http_client=DefaultHttpxClient(trust_env=False), http_async_client=DefaultAsyncHttpxClient(trust_env=False),
        **({"callbacks": [_ModelBudgetCallback(spend)], "max_tokens": spend.spec.max_output_tokens} if spend else {}),
    )


def invoke_structured(
    model: BaseChatModel, schema: type[BaseModel], messages: list[dict[str, str]], *,
    routing: ModelRequest | None = None, router: ModelRouter | None = None, queue_actions: set[str] | None = None,
):
    """Invoke a schema-bound model, returning no queue decision for an invalid reply."""
    def bind(candidate):
        if queue_actions is not None:
            from langchain_openai import ChatOpenAI

            if isinstance(candidate, ChatOpenAI):
                # A schema mapping lets the model callback settle usage before validating the response.
                output_schema = schema.model_json_schema()
                action = output_schema["properties"]["action"]
                action["enum"] = [option for option in action["enum"] if option in queue_actions]
                return candidate.with_structured_output(output_schema, strict=True, include_raw=True) | validate
        return candidate.with_structured_output(schema)

    def validate(result):
        parsed, raw = result["parsed"], result["raw"]
        if result["parsing_error"] is not None or parsed is None:
            return None
        try:
            # Validate full text to prevent a parser's partial JSON recovery from authorizing a control.
            return schema.model_validate(parsed) if raw.tool_calls else schema.model_validate_json(raw.text)
        except ValidationError:
            return None

    if router is not None and routing is not None:
        from openai import RateLimitError

        matching = router.candidates(routing, protocol="internal")
        chain, *fallbacks = [
            bind(_init_model(spec.name, ModelSpend(router, spec, routing.operation_id, routing.invocation_id),
                             queue_intake=queue_actions is not None))
            for spec in matching[:MAX_ASSISTANT_MODEL_CANDIDATES]
        ]
        if fallbacks:
            chain = chain.with_fallbacks(fallbacks, exceptions_to_handle=(RateLimitError,))
    else:
        chain = bind(model)
    return chain.invoke(messages)
