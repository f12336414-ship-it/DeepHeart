"""Model selection for controller decisions issued on behalf of a task or private message."""

import base64
from dataclasses import dataclass
from uuid import uuid4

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

    @classmethod
    def for_task(cls, root, stores, task):
        bot = task.payload.get("bot_id", "analyst")
        router = RuntimeStoreExtensions(root, stores).model_router()
        tier = stores.registry().get(bot).model_tier if router else None
        return cls(router, bot, task.task_id, task.priority, tier, task.payload.get("model_overrides", {}).get(bot))

    @classmethod
    def for_message(cls, root, stores, message, bot):
        router = RuntimeStoreExtensions(root, stores).model_router()
        tier = stores.registry().get(bot).model_tier if router else None
        return cls(router, bot, message["id"], 1, tier)

    def request(self, stage, required, default_tier):
        if self.explicit and self.router is None:
            raise ModelUnavailable("The task's explicit model requires DEEPHEART_MODEL_ROUTER_CONFIG")
        # Replanning (including after clarification or worker restart) makes a new provider call.
        # Retain task and stage attribution while reserving each physical attempt independently.
        return ModelRequest(f"{stage}:{self.owner}", self.bot, required=frozenset(required),
                            tier=self.tier or default_tier, priority=self.priority, explicit_model=self.explicit,
                            invocation_id=uuid4().hex)

    def structured(self, schema, system, prompt, stopping, adapter, *, stage, long_form=False,
                   model_factory=configured_model, timeout_seconds: float | None = None):
        request = self.request(stage, {"structured"}, "workhorse" if long_form else "fast")
        if adapter is not None:
            model = acp_model(self.router, request)
            invoke = adapter.structured_reply if long_form else adapter.select_tool
            options = {"model": model} if model else {}
            if timeout_seconds is not None:
                options["timeout_seconds"] = timeout_seconds
            return schema.model_validate(invoke(system, prompt, cancel_event=stopping, **options))
        model = None if self.router else model_factory(fast=not long_form)
        return invoke_structured(model, schema, [{"role": "system", "content": system},
                                                {"role": "user", "content": prompt}], router=self.router, routing=request)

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
