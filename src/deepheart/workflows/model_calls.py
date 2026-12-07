"""Model selection for controller decisions issued on behalf of a task or private message."""

import base64
import contextlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from deepheart.runtime.acp import AcpError, AcpQuotaError, AcpTurnTimeout
from deepheart.runtime.models.client import configured_model, invoke_structured
from deepheart.runtime.models.model_router import ModelRequest, ModelRouter, ModelUnavailable, acp_model
from .runtime_stores import RuntimeStoreExtensions


@dataclass(frozen=True)
class ControllerModels:
    router: ModelRouter | None
    bot: str
    owner: str
    priority: int
    tier: str | None
    explicit: str | None = None
    state_dir: Path | None = None
    _session_state: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @classmethod
    def for_task(cls, root, stores, task):
        bot = task.payload.get("bot_id", "analyst")
        router = RuntimeStoreExtensions(root, stores).model_router()
        tier = stores.registry().get(bot).model_tier if router else None
        return cls(
            router,
            bot,
            task.task_id,
            task.priority,
            tier,
            task.payload.get("model_overrides", {}).get(bot),
            state_dir=Path(root) if root is not None else None,
        )

    @classmethod
    def for_message(cls, root, stores, message, bot):
        router = RuntimeStoreExtensions(root, stores).model_router()
        tier = stores.registry().get(bot).model_tier if router else None
        return cls(
            router,
            bot,
            message["id"],
            1,
            tier,
            state_dir=Path(root) if root is not None else None,
        )

    @contextlib.contextmanager
    def reuse_acp_session(self, adapter: Any, *, stage: str = "muse-solve", max_turns: int = 12):
        opener = getattr(adapter, "open_structured_session", None) if adapter is not None else None
        if not callable(opener):
            yield None
            return
        with opener(max_turns=max_turns) as sess:
            if sess is None:
                yield None
                return
            self._session_state.clear()
            self._session_state.update({"stage": stage, "session": sess, "fallback_prompt": None})
            try:
                yield sess
            finally:
                self._session_state.clear()

    def is_session_continuation(self, stage: str) -> bool:
        if self._session_state.get("stage") != stage:
            return False
        sess = self._session_state.get("session")
        return sess is not None and bool(getattr(sess, "has_active_session", False))

    def set_session_fallback_prompt(self, full_prompt: str | None) -> None:
        if self._session_state:
            self._session_state["fallback_prompt"] = full_prompt

    def request(self, stage, required, default_tier):
        if self.explicit and self.router is None:
            raise ModelUnavailable("The task's explicit model requires DEEPHEART_MODEL_ROUTER_CONFIG")
        # Replanning (including after clarification or worker restart) makes a new provider call.
        # Retain task and stage attribution while reserving each physical attempt independently.
        return ModelRequest(f"{stage}:{self.owner}", self.bot, required=frozenset(required),
                            tier=self.tier or default_tier, priority=self.priority, explicit_model=self.explicit,
                            invocation_id=uuid4().hex)

    def _record_usage_best_effort(
        self,
        *,
        stage: str,
        model_name: str,
        session_reused: bool,
        prompt_chars: int,
        response_chars: int,
        usage: dict[str, Any] | None,
        duration_ms: int,
        status: str,
    ) -> None:
        if self.state_dir is None:
            return
        try:
            from deepheart.scheduling.muse_store import MuseStore

            in_tok = usage.get("input_tokens") if isinstance(usage, dict) else None
            out_tok = usage.get("output_tokens") if isinstance(usage, dict) else None
            tot_tok = usage.get("total_tokens") if isinstance(usage, dict) else None
            MuseStore(self.state_dir).record_llm_usage(
                bot_id=self.bot,
                task_id=self.owner,
                stage=stage,
                model=model_name,
                session_reused=session_reused,
                prompt_chars=prompt_chars,
                response_chars=response_chars,
                input_tokens=int(in_tok) if in_tok is not None else None,
                output_tokens=int(out_tok) if out_tok is not None else None,
                total_tokens=int(tot_tok) if tot_tok is not None else None,
                duration_ms=duration_ms,
                status=status,
            )
        except Exception:  # noqa: BLE001
            pass

    def structured(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False,
                   model_factory=configured_model, timeout_seconds: float | None = None):
        request = self.request(stage, {"structured"}, "workhorse" if long_form else "fast")
        t0 = time.monotonic()
        reused = False
        used_model = ""
        usage_dict: dict[str, Any] | None = None
        response_chars = 0
        status = "ok"
        if adapter is not None:
            model = acp_model(self.router, request)
            used_model = str(model or getattr(adapter, "agent_id", "") or "")
            invoke = adapter.structured_reply if long_form else adapter.select_tool
            options: dict[str, Any] = {"model": model} if model else {}
            if timeout_seconds is not None:
                options["timeout_seconds"] = timeout_seconds
            pinned_session = self._session_state.get("session") if self._session_state.get("stage") == stage else None
            if pinned_session is not None:
                options["pinned_session"] = pinned_session
                if fallback := self._session_state.get("fallback_prompt"):
                    options["fallback_full_prompt"] = fallback
            if hasattr(adapter, "last_turn_meta") and isinstance(adapter.last_turn_meta, dict):
                adapter.last_turn_meta = {}
            prompt_chars = len(prompt) if (pinned_session is not None and getattr(pinned_session, "has_active_session", False)) else (len(system) + len(prompt))
            try:
                raw = invoke(system, prompt, cancel_event=stopping, **options)
                meta = getattr(adapter, "last_turn_meta", None)
                if isinstance(meta, dict) and meta:
                    usage_dict = meta.get("usage") if isinstance(meta.get("usage"), dict) else None
                    reused = bool(meta.get("session_reused"))
                    response_chars = int(meta.get("response_chars") or 0)
                    if meta.get("model"):
                        used_model = str(meta["model"])
                if response_chars == 0:
                    response_chars = len(json.dumps(raw, ensure_ascii=False, default=str))
                return schema.model_validate(raw)
            except AcpQuotaError:
                status = "quota"
                raise
            except (AcpTurnTimeout, TimeoutError):
                status = "timeout"
                raise
            except (AcpError, Exception):
                status = "error"
                raise
            finally:
                self._record_usage_best_effort(
                    stage=stage,
                    model_name=used_model,
                    session_reused=reused,
                    prompt_chars=prompt_chars,
                    response_chars=response_chars,
                    usage=usage_dict,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    status=status,
                )

        model = None if self.router else model_factory(fast=not long_form)
        used_model = str(getattr(model, "model", "") or "")
        prompt_chars = len(system) + len(prompt)
        try:
            out = invoke_structured(
                model,
                schema,
                [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                router=self.router,
                routing=request,
            )
            response_chars = len(out.model_dump_json()) if hasattr(out, "model_dump_json") else len(str(out))
            return out
        except TimeoutError:
            status = "timeout"
            raise
        except Exception:
            status = "error"
            raise
        finally:
            self._record_usage_best_effort(
                stage=stage,
                model_name=used_model,
                session_reused=False,
                prompt_chars=prompt_chars,
                response_chars=response_chars,
                usage=None,
                duration_ms=int((time.monotonic() - t0) * 1000),
                status=status,
            )

    def describe_photo(self, adapter, image, instruction, stopping):
        request = self.request("document-photo", {"vision"}, "vision")
        if adapter is not None:
            model = acp_model(self.router, request)
            return adapter.describe_photo(image, instruction, cancel_event=stopping, model=model)
        model = configured_model(router=self.router, routing=request)
        uri = "data:image/jpeg;base64," + base64.b64encode(image).decode("ascii")
        return model.invoke([{"role": "user", "content": [
            {"type": "text", "text": instruction}, {"type": "image_url", "image_url": {"url": uri}},
        ]}]).text
