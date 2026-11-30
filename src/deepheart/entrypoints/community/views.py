import json
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.core import signing
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, Max
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from .models import Adoption, Publication, Release, Share
from deepheart.bots.community_package import MAX_PACKAGE, PUBLISHED, draft_parts


_INPUT_ERRORS = (ValueError, TypeError, UnicodeError, OverflowError, RecursionError, PermissionError)
_SHARES = Share.objects.select_related("sharer", "release__publication__publisher")


def _share_page(share):
    return reverse("community-share", args=[share.pk])


def _source(share):
    release = share.release
    return {"publication_id": str(release.publication_id), "release_id": str(release.pk), "version": release.number,
            "share_id": str(share.pk), "publisher": release.publication.publisher.username,
            "sharer": share.sharer.username, "sha256": release.digest}


def _return_to(request):
    target = request.POST.get("next") or request.GET.get("next") or "/mine/"
    return target if target.startswith("/") and url_has_allowed_host_and_scheme(target, set()) else "/mine/"


@never_cache
@require_http_methods(["GET", "POST"])
def account(request, register=False):
    next_url = _return_to(request)
    if request.user.is_authenticated:
        return redirect(next_url)
    if request.method == "POST":
        key = "community-auth:%s:%d" % (request.META.get("REMOTE_ADDR", ""), time.time() // 60)
        cache.add(key, 0, timeout=65)
        if cache.incr(key) > 20:
            return HttpResponse("尝试次数过多，请稍后重试。", status=429)
    data = request.POST.copy() if request.method == "POST" else None
    if data is not None:
        data["username"] = data.get("username", "").strip().lower()
    form = UserCreationForm(data=data) if register else AuthenticationForm(request, data=data)
    if data is not None and form.is_valid():
        if register:
            try:
                with transaction.atomic():
                    user = form.save()
            except IntegrityError:
                form.add_error("username", "此用户名已被注册。")
            else:
                login(request, user)
                return redirect(next_url)
        else:
            login(request, form.get_user())
            return redirect(next_url)
    return render(request, "community/account.html", {"form": form, "register": register, "next": next_url})


@require_GET
def home(request):
    from django.core.paginator import Paginator
    from django.db.models import OuterRef, Subquery
    latest = Release.objects.filter(publication=OuterRef("publication")).order_by("-number")
    releases = Release.objects.filter(pk=Subquery(latest.values("pk")[:1])).select_related("publication__publisher")
    query = request.GET.get("q", "").strip()[:100]
    if query:
        releases = releases.filter(name__icontains=query)
    page = Paginator(releases.order_by("-created_at"), 36).get_page(request.GET.get("page"))
    return render(request, "community/home.html", {"page": page, "q": query})


@login_required
@never_cache
def mine(request):
    shares = _SHARES.filter(sharer=request.user).annotate(people=Count("adoptions")).order_by("-release__created_at")
    publications = Publication.objects.filter(publisher=request.user).annotate(people=Count("adoptions"))
    totals = {p.pk: p.people for p in publications}
    for share in shares:
        share.total_people = totals.get(share.release.publication_id)
    installed = Adoption.objects.filter(installer=request.user).select_related("share__release", "share__sharer",
                                                                               "publication__publisher")
    return render(request, "community/mine.html", {"shares": shares, "installed": installed})


def _read_package(request):
    upload = request.FILES.get("file")
    if upload:
        if upload.size > MAX_PACKAGE:
            raise ValueError("Bot 包超过 1 MiB。")
        raw = upload.read(MAX_PACKAGE + 1)
    else:
        raw = request.POST.get("package", "").encode("utf-8")
    if not raw or len(raw) > MAX_PACKAGE:
        raise ValueError("请选择不超过 1 MiB 的 Bot 包。")
    package = json.loads(raw)
    return package, draft_parts(package)


@csrf_exempt
@require_POST
def handoff(request):
    # A data-only cross-site handoff. No DB/session change or privileged action here.
    origin = urlsplit(request.headers.get("Origin", ""))
    if origin.scheme not in {"http", "https"} or origin.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return HttpResponse("请从本机助手配置进入，或在社区选择 Bot 包文件。", status=403)
    try:
        package, _ = _read_package(request)
    except _INPUT_ERRORS:
        return HttpResponse("Bot 包格式或摘要无效。", status=400)
    return render(request, "community/handoff.html", {"package": package})


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def publish(request):
    if request.method == "GET":
        return render(request, "community/upload.html")
    try:
        package, (source, recipe, digest) = _read_package(request)
    except _INPUT_ERRORS:
        return render(request, "community/upload.html", {"error": "Bot 包格式或摘要无效，请重新打包。"}, status=400)
    owner = request.user
    existing = Publication.objects.filter(source_id=source).first()
    if existing and existing.publisher_id != owner.pk:
        return render(request, "community/claimed.html", {"publication": existing}, status=409)
    current = Release.objects.filter(publication=existing)
    last = current.aggregate(n=Max("number"))["n"] or 0
    binding = [owner.pk, str(source), digest]
    if request.POST.get("action") != "publish":
        proof = signing.dumps([*binding, last], salt="community.publish")
        return render(request, "community/review.html", {"package": json.dumps(package, ensure_ascii=False),
                      "recipe": recipe, "digest": digest, "proof": proof, "next_number": last + 1})
    try:
        checked = signing.loads(request.POST.get("proof", ""), salt="community.publish", max_age=1800)
    except signing.BadSignature:
        checked = []
    if checked[:3] != binding:
        return HttpResponse("发布预览已失效，请重新预览。", status=409)
    with transaction.atomic():
        pub, _ = Publication.objects.get_or_create(source_id=source, defaults={"publisher": owner})
        if pub.publisher_id != owner.pk:
            return render(request, "community/claimed.html", {"publication": pub}, status=409)
        release = pub.releases.filter(digest=digest).first()
        if release is None:
            latest = pub.releases.aggregate(n=Max("number"))["n"] or 0
            if latest != checked[3]:
                return HttpResponse("已发布其他新版本，请重新预览。", status=409)
            release = Release.objects.create(publication=pub, number=latest + 1, recipe=recipe,
                                             digest=digest, name=recipe["blueprint"]["name"])
        share, _ = Share.objects.get_or_create(release=release, sharer=owner)
    return redirect(_share_page(share))


@require_GET
def publication(request, publication_id):
    latest = get_object_or_404(Publication, pk=publication_id).releases.order_by("-number").first()
    if not latest:
        raise Http404
    return redirect(_share_page(get_object_or_404(Share, release=latest, sharer_id=latest.publication.publisher_id)))


@require_GET
def detail(request, share_id):
    share = get_object_or_404(_SHARES, pk=share_id)
    return render(request, "community/detail.html", {"share": share, "recipe": share.release.recipe,
                  "share_url": settings.PUBLIC_ORIGIN + _share_page(share)})


@login_required
@require_POST
def reshare(request, share_id):
    source = get_object_or_404(Share, pk=share_id)
    share, _ = Share.objects.get_or_create(release_id=source.release_id, sharer=request.user)
    return redirect(_share_page(share))


@require_GET
def package(request, share_id):
    share = get_object_or_404(_SHARES, pk=share_id)
    response = JsonResponse({"format": PUBLISHED, "issuer": settings.PUBLIC_ORIGIN,
                             "source": _source(share), "recipe": share.release.recipe},
                            json_dumps_params={"ensure_ascii": False})
    response["Content-Disposition"] = f'attachment; filename="DeepHeart-{share.release_id}.bot.json"'
    return response


@login_required
@never_cache
@require_POST
def install(request, share_id):
    import os
    share = get_object_or_404(Share, pk=share_id)
    ticket = signing.dumps([request.user.pk, str(share.pk)], salt="community.install")
    local = os.environ.get("DEEPHEART_LOCAL_CONSOLE_URL", "http://127.0.0.1:8765").rstrip("/")
    address = urlsplit(local)
    if (address.scheme not in {"http", "https"} or address.hostname not in {"127.0.0.1", "localhost", "::1"}
            or address.username is not None or address.password is not None or address.path or address.query or address.fragment):
        raise ValueError("本机控制台地址无效。")
    return redirect(local + "/?community=install#" + urlencode({"ticket": ticket}))


@csrf_exempt
@never_cache
@require_POST
def ticket_api(request, confirm=False):
    # These server-to-server calls use a scoped bearer ticket, never a browser session.
    if request.content_type != "application/json" or len(request.body) > 8192:
        return JsonResponse({"error": "无效的安装请求。"}, status=400)
    try:
        data = json.loads(request.body)
        if confirm:
            # Durable acknowledgement for exactly this account, link and digest.
            user, share_id, digest = signing.loads(data["receipt"], salt="community.receipt")
            share = _SHARES.get(pk=share_id)
            if digest != data["sha256"] or digest != share.release.digest:
                raise signing.BadSignature
        else:
            user, share_id = signing.loads(data["ticket"], salt="community.install", max_age=900)
            share = _SHARES.get(pk=share_id)
    except (KeyError, ValueError, TypeError, AttributeError, Share.DoesNotExist, signing.BadSignature):
        return JsonResponse({"error": "安装凭据无效或已过期，请回到分享页重新安装。"}, status=403)
    if confirm:
        first, _ = Adoption.objects.get_or_create(installer_id=user, publication_id=share.release.publication_id,
                                                  defaults={"share": share})
        return JsonResponse({"recorded": True, "first_sharer": first.share.sharer.username})
    local_key = salted_hmac("community.instance", f"{user}/{share.release_id}", algorithm="sha256").hexdigest()[:32]
    installer = get_user_model().objects.values_list("username", flat=True).get(pk=user)
    return JsonResponse({"source": _source(share), "recipe": share.release.recipe, "local_key": local_key,
                         "installer": installer,
                         "receipt": signing.dumps([user, share_id, share.release.digest], salt="community.receipt")},
                        json_dumps_params={"ensure_ascii": False})


@require_GET
def asset(request, name):
    types = {"community.css": "text/css", "publish.js": "text/javascript"}
    if name not in types:
        raise Http404
    return FileResponse((Path(__file__).with_name("assets") / name).open("rb"), content_type=types[name])
