"""Send a single proactive C2C message to the QQ identity proven by onboarding."""

import logging

import httpx
from qqbot_agent_sdk import MessageToCreate, QQApiClient


class SendFailure(Exception):
    def __init__(self, state, reason):
        super().__init__(reason)
        self.state = state


class ReplyExpired(SendFailure):
    """The provider explicitly rejected a passive reply before delivering it."""


class QQReceipt(str):
    def __new__(cls, value, quote_alias):
        result = super().__new__(cls, value)
        result.quote_alias = quote_alias
        return result


async def send_qq(credentials, content, *, reply_to=None, sequence=1):
    app_id, secret, recipient = credentials
    logging.getLogger("qqbot_agent_sdk.api_client").disabled = True
    api = QQApiClient(app_id, secret)
    try:
        await api.ensure_token()
    except Exception as exc:
        raise SendFailure("pending", "qq_token_unavailable") from exc

    async def check(response):
        status = response.status_code
        if 200 <= status < 300:
            return
        reason = f"qq_http_{status}"
        try:
            await response.aread()
            code = response.json().get("code")
            if type(code) is int:
                reason += f"_code_{code}"
        except (AttributeError, ValueError, httpx.HTTPError):
            pass
        if status == 429:
            raise SendFailure("pending", reason)
        if 400 <= status < 500 and reason.endswith("_code_40034128"):
            raise ReplyExpired("failed", reason)
        if 400 <= status < 500:
            raise SendFailure("failed", reason)
        raise SendFailure("unknown", reason)

    async with httpx.AsyncClient(event_hooks={"response": [check]}) as client:
        api.setup(client)
        try:
            message = MessageToCreate(content=content, msg_id=reply_to or "", msg_seq=sequence if reply_to else 0)
            try:
                result = await api.post_c2c_message(recipient, message)
            except ReplyExpired:
                if not reply_to:
                    raise
                result = await api.post_c2c_message(recipient, MessageToCreate(content=content))
        except SendFailure:
            raise
        except Exception as exc:
            raise SendFailure("unknown", "qq_send_unconfirmed") from exc
    receipt = result.get("id") if isinstance(result, dict) else None
    if not isinstance(receipt, str) or not receipt.strip():
        raise SendFailure("unknown", "qq_missing_receipt")
    alias = (result.get("ext_info") or {}).get("ref_idx")
    return QQReceipt(receipt, alias if isinstance(alias, str) else None)
