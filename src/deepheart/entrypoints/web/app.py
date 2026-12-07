"""Starlette HTTP + SSE local control-plane app for DeepHeart."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import mimetypes
import secrets
import sqlite3
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import quote, urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

import anyio
from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from deepheart.bots.registry import RegistryConflict
from deepheart.bots import community
from deepheart.capabilities.coding.runner import ToolBlockedError
from deepheart.memory.memory import MemoryConflict
from deepheart.runtime.errors import RelayError, TaskNotFound
from deepheart.runtime.risk_policy import ApprovalNeeded
from deepheart.runtime.storage.store import EffectNotStarted, IndeterminateEffect
from deepheart.runtime.workspace import WorkspaceError
from deepheart.scheduling.scheduler import TaskConflict
from deepheart.workflows.runtime_stores import RuntimeStoreProvider
from .schemas import (
    ApproveImportRequest,
    ApproveTaskRequest,
    BrowserContinueRequest,
    CancelTaskRequest,
    CapabilityGrantRequest,
    CapabilityStateRequest,
    ConfirmCandidateRequest,
    CommunityFileRequest,
    CommunityInstallRequest,
    CommunityPackageRequest,
    CommunityTicketRequest,
    CreateBotRequest,
    CreateRuleRequest,
    DiscoverCapabilityRequest,
    DispatchDelegationRequest,
    GcRequest,
    ImportRecipeRequest,
    IngestWebhookRequest,
    InspectAcpRequest,
    OfficeHealthCheckRequest,
    OfficeHealthRepairRequest,
    ProbeAcpAgentRequest,
    ProposeVersionRequest,
    PublishTaskRequest,
    QuickSetupAcpRequest,
    RejectCandidateRequest,
    ResumeTaskRequest,
    RollbackPlaybookRequest,
    RunProbeRequest,
    StartAcpAuthRequest,
    SteerTaskRequest,
    SubmitAcpAuthInputRequest,
    SubmitBrowserRequest,
    SubmitCodingRequest,
    SubmitReadonlyRequest,
    ToggleProbeRequest,
    UiProfilePatch,
    UpdateAcpBindingsRequest,
    UpdateOfficeScheduleRequest,
    UpdatePlaybookRequest,
    UpsertAcpAgentRequest,
    UpsertChannelProbeRequest,
    VersionActionRequest,
)
from .service import WebControlService

_T = TypeVar("_T", bound=BaseModel)
_DEV_ORIGINS = frozenset({"http://127.0.0.1:5173", "http://localhost:5173"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MUTATING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})


def _web_owner(request):
    token = request.cookies.get("deepheart_browser")
    return hashlib.sha256(token.encode()).hexdigest() if token else None


def _set_browser_cookie(response, request, token):
    response.set_cookie("deepheart_browser", token, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https", max_age=86400 * 365)


def _error_response(exc: BaseException) -> JSONResponse:
    if isinstance(exc, ConnectionError):
        return JSONResponse({"error": str(exc)}, status_code=503)
    if isinstance(exc, ValidationError):
        return JSONResponse({"error": "Invalid request payload", "details": exc.errors()}, status_code=422)
    if isinstance(exc, (KeyError, TaskNotFound)):
        detail = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
        return JSONResponse({"error": detail}, status_code=404)
    if isinstance(exc, ApprovalNeeded):
        return JSONResponse(
            {
                "error": str(exc),
                "code": "approval_required",
                "action": exc.approval.action,
                "action_sha256": exc.approval.digest,
            },
            status_code=409,
        )
    if isinstance(exc, (TaskConflict, RegistryConflict, MemoryConflict)):
        return JSONResponse({"error": str(exc)}, status_code=409)
    if isinstance(exc, PermissionError):
        return JSONResponse({"error": str(exc)}, status_code=403)
    if isinstance(
        exc,
        (
            ValueError,
            TypeError,
            RelayError,
            WorkspaceError,
            EffectNotStarted,
            IndeterminateEffect,
            ToolBlockedError,
            FileNotFoundError,
            sqlite3.OperationalError,
        ),
    ):
        return JSONResponse({"error": str(exc)}, status_code=400)
    raise exc


async def _parse_json(request: Request, model: type[_T]) -> _T:
    raw = await request.body()
    if not raw:
        return model.model_validate({})
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON body: {exc.msg}") from exc
    return model.model_validate(payload)


async def _run_sync(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))


def _is_origin_allowed(request: Request, origin: str, *, cors_dev: bool) -> bool:
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    if cors_dev and f"{parsed.scheme}://{parsed.netloc}" in _DEV_ORIGINS:
        return True
    host_header = request.headers.get("host") or request.url.netloc
    same_origin = f"{request.url.scheme}://{host_header}"
    if f"{parsed.scheme}://{parsed.netloc}" == same_origin:
        return True
    return parsed.hostname in _LOOPBACK_HOSTS and parsed.netloc == host_header


def create_app(
    state_dir: Path,
    *,
    stores: RuntimeStoreProvider | None = None,
    static_dir: Path | None = None,
    cors_dev: bool = False,
) -> Starlette:
    service = WebControlService(state_dir, stores=stores)
    resolved_static = (
        static_dir.resolve()
        if static_dir is not None
        else (Path(__file__).resolve().parent / "static").resolve()
    )

    def _handle(fn: Callable[..., Any]) -> Callable[[Request], Any]:
        async def endpoint(request: Request) -> Response:
            try:
                task_id = request.path_params.get("task_id")
                if task_id:
                    form = request.headers.get("X-DeepHeart-Form") if (
                        fn in (api_get_task, api_authorize_connection, api_browser_login) and request.url.hostname in _LOOPBACK_HOSTS
                    ) else None
                    await _run_sync(service.check_web_owner, task_id, _web_owner(request), form)
                result = await fn(request)
                if isinstance(result, Response):
                    return result
                return JSONResponse(result)
            except Exception as exc:  # noqa: BLE001
                return _error_response(exc)

        return endpoint

    async def api_health(request: Request) -> dict[str, Any]:
        return await _run_sync(service.health, _web_owner(request))

    def local_endpoint(fn, schema=None, *, with_binding=True):
        async def endpoint(request: Request) -> JSONResponse:
            try:
                peer = ipaddress.ip_address(request.client.host) if request.client else None
            except ValueError:
                peer = None
            if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped:
                peer = peer.ipv4_mapped
            if not peer or not peer.is_loopback or request.url.hostname not in _LOOPBACK_HOSTS:
                raise PermissionError("请在本机 DeepHeart 控制台操作。")
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/") and not (cors_dev and origin in _DEV_ORIGINS):
                raise PermissionError("请在本机控制台页面操作。")
            if "X-DeepHeart-Form" in request.headers:
                raise PermissionError("任务授权页仅可操作对应任务。")
            token = request.cookies.get("deepheart_browser") or secrets.token_urlsafe(32)
            args = ["web:" + hashlib.sha256(token.encode()).hexdigest()] if with_binding else []
            if "entry_id" in request.path_params:
                args.append(request.path_params["entry_id"])
            if "office_task_id" in request.path_params:
                args.append(request.path_params["office_task_id"])
            if "office_bot_id" in request.path_params:
                args.append(request.path_params["office_bot_id"])
            if "probe_id" in request.path_params:
                args.append(request.path_params["probe_id"])
            if "incident_key" in request.path_params:
                args.append(request.path_params["incident_key"])
            if schema is not None:
                if request.headers.get("content-type", "").split(";")[0] != "application/json":
                    raise HTTPException(415, "请使用 JSON 提交能力配置。")
                args.append(await _parse_json(request, schema))
            data = await _run_sync(fn, *args)
            response = JSONResponse(data, headers={"Cache-Control": "no-store"})
            if not request.cookies.get("deepheart_browser"):
                _set_browser_cookie(response, request, token)
            return response
        return _handle(endpoint)

    async def community_home(_request):
        return RedirectResponse(community.origin() + "/")

    async def api_discover_acp(_request: Request) -> dict[str, Any]:
        return await _run_sync(service.discover_acp_providers)

    async def api_acp_agents(_request: Request) -> dict[str, Any]:
        return await _run_sync(service.acp_status)

    async def api_upsert_acp_agent(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, UpsertAcpAgentRequest)
        return await _run_sync(service.upsert_acp_agent, body)

    async def api_delete_acp_agent(request: Request) -> dict[str, Any]:
        return await _run_sync(service.delete_acp_agent, request.path_params["agent_id"])

    async def api_update_acp_bindings(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, UpdateAcpBindingsRequest)
        return await _run_sync(service.update_acp_bindings, body)

    async def api_probe_acp_agent(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, ProbeAcpAgentRequest)
        return await _run_sync(
            service.probe_acp_agent,
            request.path_params["agent_id"],
            handshake=body.handshake,
            timeout_seconds=body.timeout_seconds,
        )

    async def api_quick_setup_acp(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, QuickSetupAcpRequest)
        return await _run_sync(service.quick_setup_acp, body)

    async def api_inspect_acp(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, InspectAcpRequest)
        return await _run_sync(service.inspect_acp, body)

    async def api_start_acp_auth(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, StartAcpAuthRequest)
        return await _run_sync(service.start_acp_auth, body)

    async def api_get_acp_auth_session(request: Request) -> dict[str, Any]:
        return await _run_sync(service.get_acp_auth_session, request.path_params["session_id"])

    async def api_submit_acp_auth_input(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, SubmitAcpAuthInputRequest)
        return await _run_sync(service.submit_acp_auth_input, request.path_params["session_id"], body)

    async def api_cancel_acp_auth_session(request: Request) -> dict[str, Any]:
        return await _run_sync(service.cancel_acp_auth_session, request.path_params["session_id"])

    async def api_revoke_acp_agent(request: Request) -> dict[str, Any]:
        return await _run_sync(service.revoke_acp_agent, request.path_params["agent_id"])

    async def api_list_bots(_request: Request) -> list[dict[str, Any]]:
        return await _run_sync(service.list_bots)

    async def api_create_bot(request: Request) -> JSONResponse:
        body = await _parse_json(request, CreateBotRequest)
        created = await _run_sync(service.create_bot, body)
        return JSONResponse(created, status_code=201)

    async def api_get_bot(request: Request) -> dict[str, Any]:
        return await _run_sync(service.get_bot, request.path_params["bot_id"])

    async def api_patch_bot_profile(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, UiProfilePatch)
        return await _run_sync(service.update_bot_profile, request.path_params["bot_id"], body)

    async def api_propose_bot_version(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, ProposeVersionRequest)
        return await _run_sync(service.propose_bot_version, request.path_params["bot_id"], body)

    async def api_promote_bot_version(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, VersionActionRequest)
        return await _run_sync(
            service.promote_bot_version,
            request.path_params["bot_id"],
            int(request.path_params["version"]),
            body,
        )

    async def api_rollback_bot_version(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, VersionActionRequest)
        return await _run_sync(
            service.rollback_bot_version,
            request.path_params["bot_id"],
            int(request.path_params["version"]),
            body,
        )

    async def api_archive_bot(request: Request) -> dict[str, Any]:
        return await _run_sync(service.archive_bot, request.path_params["bot_id"])

    async def api_revive_bot(request: Request) -> dict[str, Any]:
        return await _run_sync(service.revive_bot, request.path_params["bot_id"])

    async def api_delete_bot(request: Request) -> dict[str, Any]:
        return await _run_sync(service.delete_bot, request.path_params["bot_id"])

    async def api_export_bot_recipe(request: Request) -> dict[str, Any]:
        return await _run_sync(service.export_bot_recipe, request.path_params["bot_id"])

    async def api_import_bot_recipe(request: Request) -> JSONResponse:
        body = await _parse_json(request, ImportRecipeRequest)
        imported = await _run_sync(service.import_bot_recipe, body)
        return JSONResponse(imported, status_code=201)

    async def api_approve_bot_import(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, ApproveImportRequest)
        return await _run_sync(service.approve_bot_import, request.path_params["bot_id"], body)

    async def api_list_tasks(request: Request) -> list[dict[str, Any]]:
        status = request.query_params.get("status") or None
        pool = request.query_params.get("pool") or None
        bot_id = request.query_params.get("bot_id") or None
        return await _run_sync(service.list_tasks, status=status, pool=pool, bot_id=bot_id, web_owner=_web_owner(request),
                               before=request.query_params.get("before"), limit=int(request.query_params.get("limit", 50)),
                               dialog_id=request.query_params.get("dialog_id"), ids=tuple(request.query_params.getlist("id")))

    async def api_get_task(request: Request) -> dict[str, Any]:
        return await _run_sync(service.get_task, request.path_params["task_id"])

    async def api_notification_access(request: Request) -> Response:
        if request.url.hostname not in _LOOPBACK_HOSTS or "X-DeepHeart-Form" in request.headers:
            raise PermissionError("请在本机网页的通知查询结果中操作。")
        result = await _run_sync(service.notification_access, request.path_params["task_id"], _web_owner(request), request.method)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def api_submit_readonly(request: Request) -> JSONResponse:
        return await submit_dialog(request, service.submit_readonly)

    async def api_dispatch(request: Request) -> JSONResponse:
        return await submit_dialog(request, service.dispatch_task)

    async def submit_dialog(request, submit):
        body = await _parse_json(request, SubmitReadonlyRequest)
        token = request.cookies.get("deepheart_browser") or secrets.token_urlsafe(32)
        owner = hashlib.sha256(token.encode()).hexdigest()
        conversation = body.conversation_id
        if not conversation:
            # One-shot clients still have a private scope. Explicit task retries retain it.
            conversation = str(uuid5(NAMESPACE_URL, "deepheart-task/" + body.task_id) if body.task_id else uuid4())
        key = hashlib.sha256(json.dumps([owner, body.bot_id, conversation]).encode()).hexdigest()
        dialog = {"owner": owner, "key": key, "id": conversation}
        task = await _run_sync(submit, body, web_dialog=dialog)
        reply = JSONResponse(task, status_code=201, headers={"Cache-Control": "no-store"})
        if not request.cookies.get("deepheart_browser"):
            _set_browser_cookie(reply, request, token)
        return reply

    async def api_authorize_connection(request: Request) -> JSONResponse:
        if request.url.hostname not in _LOOPBACK_HOSTS or request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise PermissionError("请使用本机 DeepHeart 授权页。")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 12000:
                raise ValueError("授权请求过大。")
            raw.extend(chunk)
        try:
            fields = json.loads(raw)
            identify = request.url.path.endswith("/identify")
            required = {"pause_version", "account"} if identify else {"pause_version", "account", "secret"}
            if (not isinstance(fields, dict) or set(fields) != required
                    or type(fields["pause_version"]) is not int
                    or not isinstance(fields["account"], str) or len(fields["account"]) > 320
                    or (not identify and not isinstance(fields["secret"], str))):
                raise ValueError
        except (UnicodeError, ValueError):
            raise ValueError("授权请求格式无效。") from None
        if identify:
            result = await _run_sync(service.identify_connection, request.path_params["task_id"],
                                     fields["pause_version"], fields["account"])
        else:
            result = await _run_sync(service.authorize_connection, request.path_params["task_id"],
                                     fields["pause_version"], fields["account"], fields["secret"])
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def api_browser_login(request: Request) -> JSONResponse:
        if request.url.hostname not in _LOOPBACK_HOSTS or request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise PermissionError("请使用本机 DeepHeart 登录页。")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 32768:
                raise ValueError("登录请求过大。")
            raw.extend(chunk)
        try:
            fields = json.loads(raw)
            if (not isinstance(fields, dict)
                    or not set(fields).issubset({"pause_version", "mode", "username", "password", "cookies"})
                    or type(fields.get("pause_version")) is not int
                    or fields.get("mode") not in {"window", "cookies", "credentials"}
                    or not isinstance(fields.get("username", ""), str) or len(fields.get("username", "")) > 320
                    or not isinstance(fields.get("password", ""), str) or len(fields.get("password", "")) > 2048
                    or not isinstance(fields.get("cookies", ""), str) or len(fields.get("cookies", "")) > 16384):
                raise ValueError
        except (UnicodeError, ValueError):
            raise ValueError("登录请求格式无效。") from None
        result = await _run_sync(
            service.submit_browser_login,
            request.path_params["task_id"],
            fields["pause_version"],
            mode=fields["mode"],
            username=fields.get("username", ""),
            password=fields.get("password", ""),
            cookies=fields.get("cookies", ""),
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def api_submit_coding(request: Request) -> JSONResponse:
        body = await _parse_json(request, SubmitCodingRequest)
        return JSONResponse(await _run_sync(service.submit_coding, body), status_code=201)

    async def api_submit_browser(request: Request) -> JSONResponse:
        body = await _parse_json(request, SubmitBrowserRequest)
        return JSONResponse(await _run_sync(service.submit_browser, body), status_code=201)

    async def api_steer_task(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, SteerTaskRequest)
        return await _run_sync(service.steer_task, request.path_params["task_id"], body)

    async def api_cancel_task(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, CancelTaskRequest)
        return await _run_sync(service.cancel_task, request.path_params["task_id"], body)

    async def api_resume_task(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, ResumeTaskRequest)
        return await _run_sync(service.resume_task, request.path_params["task_id"], body)

    async def api_approve_task(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, ApproveTaskRequest)
        return await _run_sync(service.approve_task, request.path_params["task_id"], body)

    async def api_browser_continue(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, BrowserContinueRequest)
        return await _run_sync(service.continue_browser, request.path_params["task_id"], body)

    async def api_task_patch(request: Request) -> dict[str, Any]:
        return await _run_sync(service.get_task_patch, request.path_params["task_id"])

    async def api_result_file(request: Request) -> Response:
        artifact = await _run_sync(service.result_file, request.path_params["task_id"])
        filename = quote(artifact.filename, safe="")
        return Response(
            artifact.content,
            media_type=mimetypes.guess_type(artifact.filename)[0] or "application/octet-stream",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
                     "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def api_task_artifact(request: Request) -> dict[str, Any]:
        return await _run_sync(
            service.read_task_artifact,
            request.path_params["task_id"],
            request.path_params["artifact_id"],
        )

    async def api_publish_task(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, PublishTaskRequest)
        return await _run_sync(service.publish_task, request.path_params["task_id"], body)

    async def api_events(request: Request) -> dict[str, Any]:
        after = int(request.query_params.get("after", "0"))
        limit = int(request.query_params.get("limit", "100"))
        task_id = request.query_params.get("task_id") or None
        return await _run_sync(service.list_events, after=after, task_id=task_id, limit=limit, web_owner=_web_owner(request),
                               recent=request.query_params.get("recent") == "1")

    async def api_events_stream(request: Request) -> StreamingResponse:
        after_raw = request.headers.get("last-event-id") or request.query_params.get("after") or "0"
        cursor = max(0, int(after_raw))
        task_id = request.query_params.get("task_id") or None

        async def generator():
            nonlocal cursor
            idle_ticks = 0
            while True:
                if await request.is_disconnected():
                    return
                page = await _run_sync(service.list_events, after=cursor, task_id=task_id, limit=100,
                                       web_owner=_web_owner(request))
                events = page["events"]
                if events:
                    idle_ticks = 0
                    for event in events:
                        cursor = max(cursor, int(event["cursor"]))
                        data = json.dumps(event, ensure_ascii=False)
                        yield f"id: {event['cursor']}\nevent: task_event\ndata: {data}\n\n"
                else:
                    idle_ticks += 1
                    if idle_ticks >= 30:  # ~15s at 0.5s interval
                        idle_ticks = 0
                        yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def api_memory_rules(request: Request) -> dict[str, Any]:
        scope = request.query_params.get("scope") or None
        space_id = request.query_params.get("space_id") or None
        bot_id = request.query_params.get("bot_id") or None
        limit = int(request.query_params.get("limit", "100"))
        return await _run_sync(
            service.list_memory_rules, scope=scope, space_id=space_id, bot_id=bot_id, limit=limit
        )

    async def api_create_memory_rule(request: Request) -> JSONResponse:
        body = await _parse_json(request, CreateRuleRequest)
        return JSONResponse(await _run_sync(service.put_memory_rule, body), status_code=201)

    async def api_memory_entries(request: Request) -> dict[str, Any]:
        query = request.query_params.get("query", "")
        scope = request.query_params.get("scope") or None
        space_id = request.query_params.get("space_id") or None
        bot_id = request.query_params.get("bot_id") or None
        limit = int(request.query_params.get("limit", "50"))
        return await _run_sync(
            service.search_memory, query=query, scope=scope, space_id=space_id, bot_id=bot_id, limit=limit
        )

    async def api_memory_candidates(request: Request) -> dict[str, Any]:
        repo = request.query_params.get("repo") or None
        space_id = request.query_params.get("space_id") or None
        limit = int(request.query_params.get("limit", "50"))
        offset = int(request.query_params.get("offset", "0"))
        return await _run_sync(
            service.list_memory_candidates, repo=repo, space_id=space_id, limit=limit, offset=offset
        )

    async def api_confirm_candidate(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, ConfirmCandidateRequest)
        return await _run_sync(service.confirm_memory_candidate, request.path_params["candidate_id"], body)

    async def api_reject_candidate(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, RejectCandidateRequest)
        return await _run_sync(service.reject_memory_candidate, request.path_params["candidate_id"], body)

    async def api_gc(request: Request) -> dict[str, Any]:
        body = await _parse_json(request, GcRequest)
        return await _run_sync(service.run_gc, body)

    async def spa_fallback(request: Request) -> Response:
        rel_path = request.path_params.get("path", "").lstrip("/")
        if rel_path.startswith("api/"):
            return JSONResponse({"error": "Not found"}, status_code=404)
        if resolved_static.is_dir():
            if rel_path:
                candidate = (resolved_static / rel_path).resolve()
                if candidate.is_relative_to(resolved_static) and candidate.is_file():
                    return FileResponse(candidate)
            index = resolved_static / "index.html"
            if index.is_file():
                response = FileResponse(index, headers={"Cache-Control": "no-store"})
                if not request.cookies.get("deepheart_browser"):
                    _set_browser_cookie(response, request, secrets.token_urlsafe(32))
                return response
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>DeepHeart UI</title>"
            "<body style='font-family:system-ui;background:#09090b;color:#f4f4f5;padding:2rem'>"
            "<h1>DeepHeart Web Control Plane</h1>"
            "<p>Frontend build assets were not found in <code>static/</code>. "
            "Run <code>pnpm --dir frontend build</code> to build the UI bundle.</p></body>",
            status_code=503,
        )

    routes = [
        Route("/community", _handle(community_home), methods=["GET"]),
        Route("/api/v1/community/package", local_endpoint(service.community_package, CommunityPackageRequest), methods=["POST"]),
        Route("/api/v1/community/file", local_endpoint(lambda req: community.verify_file(req.package), CommunityFileRequest, with_binding=False), methods=["POST"]),
        Route("/api/v1/community/preview", local_endpoint(lambda req: community.preview(req.ticket), CommunityTicketRequest, with_binding=False), methods=["POST"]),
        Route("/api/v1/community/install", local_endpoint(service.install_community_bot, CommunityInstallRequest, with_binding=False), methods=["POST"]),
        Route("/api/v1/health", _handle(api_health), methods=["GET"]),
        Route("/api/v1/office/live", local_endpoint(service.office_live, with_binding=False), methods=["GET"]),
        Route("/api/v1/office/usage", local_endpoint(service.office_usage, with_binding=False), methods=["GET"]),
        Route(
            "/api/v1/office/tasks/{office_task_id}/approve",
            local_endpoint(service.office_approve_task, ApproveTaskRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/tasks/{office_task_id}/cancel",
            local_endpoint(service.office_cancel_task, CancelTaskRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/tasks/{office_task_id}/resume",
            local_endpoint(service.office_resume_task, ResumeTaskRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/bots/{office_bot_id}/wake",
            local_endpoint(service.office_wake_bot, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/bots/{office_bot_id}/schedule",
            local_endpoint(service.office_update_schedule, UpdateOfficeScheduleRequest, with_binding=False),
            methods=["PUT"],
        ),
        Route(
            "/api/v1/office/bots/{office_bot_id}/playbook",
            local_endpoint(service.office_get_playbook, with_binding=False),
            methods=["GET"],
        ),
        Route(
            "/api/v1/office/bots/{office_bot_id}/playbook",
            local_endpoint(service.office_update_playbook, UpdatePlaybookRequest, with_binding=False),
            methods=["PUT"],
        ),
        Route(
            "/api/v1/office/bots/{office_bot_id}/playbook/rollback",
            local_endpoint(service.office_rollback_playbook, RollbackPlaybookRequest, with_binding=False),
            methods=["POST"],
        ),
        Route("/api/v1/office/probes", local_endpoint(service.office_list_probes, with_binding=False), methods=["GET"]),
        Route(
            "/api/v1/office/probes",
            local_endpoint(service.office_upsert_probe, UpsertChannelProbeRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/probes/{probe_id}/toggle",
            local_endpoint(service.office_toggle_probe, ToggleProbeRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/probes/{probe_id}/run",
            local_endpoint(service.office_run_probe, RunProbeRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/probes/{probe_id}",
            local_endpoint(service.office_delete_probe, with_binding=False),
            methods=["DELETE"],
        ),
        Route(
            "/api/v1/office/probes/{probe_id}/ingest",
            local_endpoint(service.office_ingest_webhook, IngestWebhookRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/delegations",
            local_endpoint(service.office_dispatch_delegation, DispatchDelegationRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/health/check",
            local_endpoint(service.office_check_health, OfficeHealthCheckRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/health/repair",
            local_endpoint(service.office_repair_health_incident, OfficeHealthRepairRequest, with_binding=False),
            methods=["POST"],
        ),
        Route(
            "/api/v1/office/health/incidents/{incident_key:path}/resolve",
            local_endpoint(service.office_resolve_health_incident, with_binding=False),
            methods=["POST"],
        ),
        Route("/api/v1/capabilities", local_endpoint(service.capability_inventory), methods=["GET"]),
        Route("/api/v1/capabilities/discover", local_endpoint(service.discover_capabilities, DiscoverCapabilityRequest),
              methods=["POST"]),
        Route("/api/v1/capabilities/{entry_id}/state", local_endpoint(service.set_capability_state, CapabilityStateRequest),
              methods=["POST"]),
        Route("/api/v1/capabilities/{entry_id}/grants", local_endpoint(service.set_capability_grant, CapabilityGrantRequest),
              methods=["POST"]),
        Route("/api/v1/acp/discover", _handle(api_discover_acp), methods=["GET"]),
        Route("/api/v1/acp/inspect", _handle(api_inspect_acp), methods=["POST"]),
        Route("/api/v1/acp/setup", _handle(api_quick_setup_acp), methods=["POST"]),
        Route("/api/v1/acp/auth/sessions", _handle(api_start_acp_auth), methods=["POST"]),
        Route("/api/v1/acp/auth/sessions/{session_id}", _handle(api_get_acp_auth_session), methods=["GET"]),
        Route(
            "/api/v1/acp/auth/sessions/{session_id}/input",
            _handle(api_submit_acp_auth_input),
            methods=["POST"],
        ),
        Route("/api/v1/acp/auth/sessions/{session_id}", _handle(api_cancel_acp_auth_session), methods=["DELETE"]),
        Route("/api/v1/acp/agents", _handle(api_acp_agents), methods=["GET"]),
        Route("/api/v1/acp/agents", _handle(api_upsert_acp_agent), methods=["POST"]),
        Route("/api/v1/acp/agents/{agent_id}", _handle(api_delete_acp_agent), methods=["DELETE"]),
        Route("/api/v1/acp/agents/{agent_id}/probe", _handle(api_probe_acp_agent), methods=["POST"]),
        Route("/api/v1/acp/agents/{agent_id}/revoke", _handle(api_revoke_acp_agent), methods=["POST"]),
        Route("/api/v1/acp/bindings", _handle(api_update_acp_bindings), methods=["PUT"]),
        Route("/api/v1/bots", _handle(api_list_bots), methods=["GET"]),
        Route("/api/v1/bots", _handle(api_create_bot), methods=["POST"]),
        Route("/api/v1/bots/import", _handle(api_import_bot_recipe), methods=["POST"]),
        Route("/api/v1/bots/{bot_id}", _handle(api_get_bot), methods=["GET"]),
        Route("/api/v1/bots/{bot_id}", _handle(api_delete_bot), methods=["DELETE"]),
        Route("/api/v1/bots/{bot_id}/profile", _handle(api_patch_bot_profile), methods=["PATCH"]),
        Route("/api/v1/bots/{bot_id}/versions", _handle(api_propose_bot_version), methods=["POST"]),
        Route("/api/v1/bots/{bot_id}/versions/{version:int}/promote", _handle(api_promote_bot_version), methods=["POST"]),
        Route("/api/v1/bots/{bot_id}/versions/{version:int}/rollback", _handle(api_rollback_bot_version), methods=["POST"]),
        Route("/api/v1/bots/{bot_id}/archive", _handle(api_archive_bot), methods=["POST"]),
        Route("/api/v1/bots/{bot_id}/revive", _handle(api_revive_bot), methods=["POST"]),
        Route("/api/v1/bots/{bot_id}/export", _handle(api_export_bot_recipe), methods=["GET"]),
        Route("/api/v1/bots/{bot_id}/approve-import", _handle(api_approve_bot_import), methods=["POST"]),
        Route("/api/v1/tasks", _handle(api_list_tasks), methods=["GET"]),
        Route("/api/v1/tasks/readonly", _handle(api_submit_readonly), methods=["POST"]),
        Route("/api/v1/tasks/dispatch", _handle(api_dispatch), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/connection/authorize", _handle(api_authorize_connection), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/connection/identify", _handle(api_authorize_connection), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/browser-login", _handle(api_browser_login), methods=["POST"]),
        Route("/api/v1/tasks/coding", _handle(api_submit_coding), methods=["POST"]),
        Route("/api/v1/tasks/browser", _handle(api_submit_browser), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}", _handle(api_get_task), methods=["GET"]),
        Route("/api/v1/tasks/{task_id}/notification-access", _handle(api_notification_access), methods=["GET", "POST", "DELETE"]),
        Route("/api/v1/tasks/{task_id}/steer", _handle(api_steer_task), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/cancel", _handle(api_cancel_task), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/resume", _handle(api_resume_task), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/approve", _handle(api_approve_task), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/browser-continue", _handle(api_browser_continue), methods=["POST"]),
        Route("/api/v1/tasks/{task_id}/patch", _handle(api_task_patch), methods=["GET"]),
        Route("/api/v1/tasks/{task_id}/result/file", _handle(api_result_file), methods=["GET"]),
        Route("/api/v1/tasks/{task_id}/artifacts/{artifact_id}", _handle(api_task_artifact), methods=["GET"]),
        Route("/api/v1/tasks/{task_id}/publish", _handle(api_publish_task), methods=["POST"]),
        Route("/api/v1/events", _handle(api_events), methods=["GET"]),
        Route("/api/v1/events/stream", _handle(api_events_stream), methods=["GET"]),
        Route("/api/v1/memory/rules", _handle(api_memory_rules), methods=["GET"]),
        Route("/api/v1/memory/rules", _handle(api_create_memory_rule), methods=["POST"]),
        Route("/api/v1/memory/entries", _handle(api_memory_entries), methods=["GET"]),
        Route("/api/v1/memory/candidates", _handle(api_memory_candidates), methods=["GET"]),
        Route("/api/v1/memory/candidates/{candidate_id}/confirm", _handle(api_confirm_candidate), methods=["POST"]),
        Route("/api/v1/memory/candidates/{candidate_id}/reject", _handle(api_reject_candidate), methods=["POST"]),
        Route("/api/v1/maintenance/gc", _handle(api_gc), methods=["POST"]),
        Route("/", spa_fallback, methods=["GET"]),
        Route("/{path:path}", spa_fallback, methods=["GET"]),
    ]

    async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async def retry_receipts():
            while True:
                try:
                    await _run_sync(service.flush_community_receipts)
                except sqlite3.OperationalError:
                    logging.getLogger(__name__).exception("Unable to read or update local community receipts")
                await asyncio.sleep(60)

        retry = asyncio.create_task(retry_receipts())
        try:
            yield
        finally:
            retry.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await retry
            service.close()

    app = Starlette(
        routes=routes,
        exception_handlers={HTTPException: http_exception_handler},
        lifespan=lifespan,
    )

    class _OriginAndCorsMiddleware:
        def __init__(self, inner_app, *, allow_dev_cors: bool) -> None:
            self.inner_app = inner_app
            self.allow_dev_cors = allow_dev_cors

        async def __call__(self, scope, receive, send) -> None:
            if scope["type"] != "http":
                await self.inner_app(scope, receive, send)
                return
            req = Request(scope)
            origin = req.headers.get("origin")
            if self.allow_dev_cors and req.method == "OPTIONS" and origin in _DEV_ORIGINS:
                res = Response(
                    status_code=204,
                    headers={
                        "Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type, Last-Event-ID",
                    },
                )
                await res(scope, receive, send)
                return
            if req.url.path.startswith("/api/") and req.method in _MUTATING_METHODS and origin is not None:
                if not _is_origin_allowed(req, origin, cors_dev=self.allow_dev_cors):
                    res = JSONResponse({"error": "Cross-origin write request rejected"}, status_code=403)
                    await res(scope, receive, send)
                    return

            async def send_with_cors(message):
                if message["type"] == "http.response.start" and self.allow_dev_cors and origin in _DEV_ORIGINS:
                    raw_headers = list(message.get("headers", ()))
                    raw_headers.append((b"access-control-allow-origin", origin.encode("latin1")))
                    message = {**message, "headers": raw_headers}
                await send(message)

            await self.inner_app(scope, receive, send_with_cors)

    app.add_middleware(_OriginAndCorsMiddleware, allow_dev_cors=cors_dev)

    return app
