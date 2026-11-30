import copy
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import pytest

from deepheart.bots import community as local
from deepheart.bots.recipes import inspect_import
from deepheart.bots.registry import BotCard, BotRegistry
from deepheart.entrypoints.web.schemas import CommunityPackageRequest


@pytest.fixture(scope="module")
def portal(tmp_path_factory):
    django = pytest.importorskip("django")
    with pytest.MonkeyPatch.context() as env:
        state = tmp_path_factory.mktemp("community-db")
        env.setenv("DJANGO_SETTINGS_MODULE", "deepheart.entrypoints.community.settings")
        env.setenv("DEEPHEART_COMMUNITY_STATE", str(state))
        env.setenv("DEEPHEART_COMMUNITY_URL", "http://localhost:18766")
        django.setup()
        from django.conf import settings
        from django.core.management import call_command
        from django.test import Client
        assert settings.DATABASES["default"]["NAME"] == state / "community.sqlite3"
        call_command("migrate", interactive=False, verbosity=0)
        yield lambda: Client(HTTP_HOST="localhost:18766")


def register(client, name):
    result = client.post("/register/", {"username": name, "password1": "Bamboo!47!orchid", "password2": "Bamboo!47!orchid"})
    assert result.status_code == 302


def publish(client, package):
    data = {"package": json.dumps(package)}
    review = client.post("/publish/", data)
    assert review.status_code == 200
    proof = re.search('name="proof" value="([^"]+)"', review.content.decode())[1]
    result = client.post("/publish/", {**data, "proof": proof, "action": "publish"})
    assert result.status_code == 302
    return result.url


def test_attribution_across_accounts_files_versions_and_receipt_retries(portal, tmp_path, monkeypatch):
    from deepheart.entrypoints.community.models import Adoption, Publication, Release
    from django.db import close_old_connections
    a, b, c, anonymous = (portal() for _ in range(4))
    for client, name in ((a, "authorone"), (b, "sharefriend"), (c, "privateinstaller")):
        register(client, name)
    registry = BotRegistry(tmp_path / "local.db")
    registry.register(BotCard("mail", "邮箱助手", "整理邮件", "private instructions"))
    req = CommunityPackageRequest(bot_id="mail", version=1, public_prompt="公开邮件整理说明")
    package = local.make_package(registry, tmp_path, req)["package"]
    assert "private instructions" not in json.dumps(package)
    link = publish(a, package)
    assert publish(a, package) == link
    shared = b.post(link + "reshare/").url
    assert shared != link and b.post(link + "reshare/").url == shared
    assert "sharefriend" in anonymous.get(shared).content.decode()
    envelope = anonymous.get(shared + "package/").json()
    ticket = parse_qs(urlsplit(c.post(shared + "install/").url).fragment)["ticket"][0]
    assert not Adoption.objects.exists()

    down = False
    def exchange(path, payload=None):
        if down and "confirm" in path:
            raise ConnectionError
        response = anonymous.get(path) if payload is None else anonymous.post(path, payload, content_type="application/json")
        if response.status_code != 200:
            raise ValueError("remote rejected")
        return response.json()
    monkeypatch.setattr(local, "_exchange", exchange)
    assert local.verify_file(envelope)["url"].endswith(shared)
    tampered = copy.deepcopy(envelope)
    tampered["source"]["publisher"] = "fake"
    with pytest.raises(ValueError):
        local.verify_file(tampered)
    preview = local.preview(ticket)
    assert preview["installer"] == "privateinstaller"
    assert (preview["source"]["publisher"], preview["source"]["sharer"]) == ("authorone", "sharefriend")
    with pytest.raises(ValueError):
        local.install(registry, ticket, "0" * 64)
    assert not Adoption.objects.exists()
    down = True
    result = local.install(registry, ticket, preview["source"]["sha256"])
    assert not result["recorded"] and not Adoption.objects.exists()
    assert registry.get(result["bot_id"]).status == "archived"
    assert not registry.get(result["bot_id"]).tools
    assert inspect_import(registry, result["bot_id"])["digest"] == preview["source"]["sha256"]
    # Process restart, lost ack and a retry from another link must preserve first attribution.
    down = False
    registry = BotRegistry(tmp_path / "local.db")
    other_ticket = parse_qs(urlsplit(c.post(link + "install/").url).fragment)["ticket"][0]
    assert local.install(registry, other_ticket, preview["source"]["sha256"])["bot_id"] == result["bot_id"]
    assert local.flush_receipts(registry)
    assert str(Adoption.objects.get().share_id) in shared
    assert "本链接 1 人" in b.get("/mine/").content.decode()
    assert "privateinstaller" not in b.get("/mine/").content.decode()
    assert "privateinstaller" not in a.get("/mine/").content.decode()
    assert anonymous.get("/mine/").status_code == 302

    # Update arrives under the same publication, with a fresh, unprivileged local Bot.
    updated = local.make_package(registry, tmp_path, req.model_copy(update={"public_prompt": "新的公开说明"}))["package"]
    latest = publish(a, updated)
    assert latest != link and Publication.objects.count() == 1 and Release.objects.count() == 2
    assert anonymous.get(shared + "package/").json() == envelope
    t2 = parse_qs(urlsplit(c.post(latest + "install/").url).fragment)["ticket"][0]
    r2 = local.install(registry, t2, local.preview(t2)["source"]["sha256"])
    assert r2["bot_id"] != result["bot_id"] and Adoption.objects.count() == 1
    assert r2["first_sharer"] == "sharefriend"
    assert "Bot 累计 1 人安装" in a.get("/mine/").content.decode()
    # Even possession of an unpublished draft does not confer authority over A's Bot.
    claimed = b.post("/publish/", {"package": json.dumps(package)})
    assert claimed.status_code == 409 and "生成我的分享链接" in claimed.content.decode()
    assert Publication.objects.count() == 1
    assert anonymous.get(link + "package/").json()["source"]["publisher"] == "authorone"

    d = portal()
    register(d, "secondinstaller")
    t3 = parse_qs(urlsplit(d.post(shared + "install/").url).fragment)["ticket"][0]
    receipt = local.resolve(t3)
    def acknowledge(_):
        try:
            return portal().post("/api/install/confirm/", {"receipt": receipt["receipt"], "sha256": receipt["source"]["sha256"]},
                                 content_type="application/json").status_code
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(acknowledge, range(3))) == [200, 200, 200]
    assert Adoption.objects.count() == 2


def test_expired_receipt_does_not_block_another_install_or_repeat_success(tmp_path, monkeypatch):
    registry = BotRegistry(tmp_path / "bots.db")
    seen = []
    def confirm(path, payload):
        seen.append(payload["receipt"])
        if payload["receipt"] == "stale":
            raise ValueError("rejected")
        return {"recorded": True, "first_sharer": "publisher"}
    monkeypatch.setattr(local, "_exchange", confirm)
    with registry._db.write() as db:
        for key in ("stale", "valid"):
            db.execute("INSERT INTO community_bot_installs VALUES (?,?,?,?)",
                       (key, local.origin(), json.dumps({"sha256": "a" * 64}), key))
    assert not local.flush_receipts(registry)
    assert local.flush_receipts(BotRegistry(tmp_path / "bots.db"))
    assert seen == ["stale", "valid"]
    with registry._db.connect() as db:
        assert db.execute("SELECT retry_at FROM community_receipt_errors WHERE bot_id='stale'").fetchone()[0] is None
    assert local.source_for(registry, "valid")["first_sharer"] == "publisher"


def test_incomplete_community_reply_is_retried(tmp_path, monkeypatch):
    import httpx

    registry = BotRegistry(tmp_path / "bots.db")
    responses = iter((httpx.Response(200, content=b"{"),
                      httpx.Response(200, json={"recorded": True, "first_sharer": "publisher"})))
    client = httpx.Client
    transport = httpx.MockTransport(lambda request: next(responses))
    monkeypatch.setattr(local.httpx, "Client", lambda **kw: client(transport=transport, **kw))
    with registry._db.write() as db:
        db.execute("INSERT INTO community_bot_installs VALUES (?,?,?,?)",
                   ("bot", local.origin(), json.dumps({"sha256": "a" * 64}), "test-receipt"))
    assert not local.flush_receipts(registry, "bot")
    assert local.flush_receipts(registry, "bot")
    assert local.source_for(registry, "bot")["first_sharer"] == "publisher"


def test_authority_and_browser_boundaries(portal):
    from django.test import Client
    csrf = Client(enforce_csrf_checks=True, HTTP_HOST="localhost:18766")
    assert csrf.post("/register/", {"username": "fake"}).status_code == 403
    assert csrf.get("/api/v1/bots").status_code == 404
    assert csrf.post("/api/install/resolve/", {"ticket": "changed"}, content_type="application/json").status_code == 403
    assert csrf.post("/api/install/confirm/", {"receipt": "changed"}, content_type="application/json").status_code == 403
    assert csrf.post("/handoff/", {}, HTTP_ORIGIN="https://unrelated.example").status_code == 403
    assert "next=/publish/" in csrf.get("/login/?next=/publish/").content.decode()
