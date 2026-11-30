from io import BytesIO
from types import SimpleNamespace

from docx import Document
import pytest

from deepheart.capabilities.notifications.weixin import PROVIDER
from deepheart.runtime.connection_grants import GrantCipher
from deepheart.runtime.state import relay_thread
from deepheart.runtime.storage.store import ArtifactStore
from deepheart.scheduling.conversations import Conversations, MAX_PHOTO_BYTES
from deepheart.scheduling.notifications import Notifications, identity
from deepheart.workflows.notifications import take_and_send
from deepheart.workflows.runtime_stores import SQLiteRuntimeStores


def enroll(root, peer="owner"):
    store = Conversations(root)
    binding = identity("intake", "weixin", "app", peer)
    credentials = ["app", "test-token", peer, "https://" + PROVIDER]
    sealed = GrantCipher(root).seal("intake", "weixin", PROVIDER, binding, credentials)
    store.configure(binding, "app", peer, ["intake", "other"], channel="weixin", new_binding=("intake", sealed))
    return store, binding


def receive(root, store, platform_id, text="", *, peer="owner", materials=(), simulated=False):
    binding = identity("intake", "weixin", "app", peer)
    scope = identity("inbound", binding, platform_id)
    context = GrantCipher(root).seal("intake", "weixin", PROVIDER, scope, ["context-" + platform_id])
    return store.receive("app", peer, platform_id, text, channel="weixin", sealed_context=context,
                         simulated=simulated, materials=materials)


def assign(store, key, bot="intake"):
    store.pin(key, {"bot": bot, "entry_bot": "intake", "ref": None})
    store.submitted(key)


def make_word(root, key):
    doc = Document()
    doc.add_paragraph("原微信会话的成果")
    out = BytesIO()
    doc.save(out)
    return SQLiteRuntimeStores(root).artifacts().put(relay_thread(key), "工作总结.docx", out.getvalue())


def test_mixed_materials_are_idempotent_and_scoped_to_recipient(tmp_path):
    chat, binding = enroll(tmp_path)
    enroll(tmp_path, "colleague")
    # This byte sequence stands in for the JPEG normalized by the independent media adapter.
    jpeg = bytes.fromhex("ffd8ffe0ffd9")
    item = receive(tmp_path, chat, "1", "本年度材料", materials=[("照片", "", jpeg), ("往年.docx", "旧稿")])
    assert receive(tmp_path, chat, "1", "重投", materials=[("重复.txt", "重复")]) == item
    assert chat.current_materials(item) == [
        {"name": "照片", "chars": 0, "has_photo": 1}, {"name": "往年.docx", "chars": 2, "has_photo": 0}]
    assign(chat, item)
    private = receive(tmp_path, chat, "2", "给另一个 Bot", materials=[("机密.txt", "绝密")])
    assign(chat, private, "other")
    colleague = receive(tmp_path, chat, "1", "其他人", peer="colleague")
    assign(chat, colleague)
    draft = receive(tmp_path, chat, "3", "生成 Word")
    assign(chat, draft)
    assert chat.document_inputs(draft, "intake") == [
        {"message": "本年度材料"}, {"source": "照片", "text": "", "photo_jpeg": jpeg},
        {"source": "往年.docx", "text": "旧稿"}, {"message": "生成 Word"}]
    assert chat.document_inputs(draft, "other") == []
    assert chat.document_inputs(colleague, "intake") == [{"message": "其他人"}]
    assert chat.document_inputs(private, "other") == [{"message": "给另一个 Bot"}, {"source": "机密.txt", "text": "绝密"}]
    assert receive(tmp_path, chat, "fake", "/new", simulated=True) is None
    assert len(chat.document_inputs(draft, "intake")) == 4
    no_context = chat.receive("app", "owner", "fake", "缺少平台上下文", channel="weixin")
    assign(chat, no_context)
    assert chat.document_inputs(no_context, "intake") == []
    with pytest.raises(ValueError):
        chat.configure(binding, "app", "new-owner", ["intake"], channel="weixin")
    receive(tmp_path, chat, "4", "/new")
    new = receive(tmp_path, chat, "5", "生成新文档")
    assign(chat, new)
    assert chat.document_inputs(new, "intake") == [{"message": "生成新文档"}]
    assert chat.document_inputs(draft, "intake") == []


def test_photo_limit_rolls_back_inbound_and_expiry_clears_data(tmp_path):
    chat, _ = enroll(tmp_path)
    with pytest.raises(ValueError, match="1 MiB"):
        receive(tmp_path, chat, "upload", materials=[("照片", "", b"\xff\xd8" + bytes(MAX_PHOTO_BYTES))])
    photo = b"\xff\xd8\xff\xd9"
    key = receive(tmp_path, chat, "upload", materials=[("照片", "", photo)])
    assert chat.current_materials(key)[0]["has_photo"]
    with chat.db.write() as con:
        con.execute("UPDATE chat_inbox SET expires=0 WHERE id=?", (key,))
    assert chat.current_materials(key) == []
    chat.publish(SimpleNamespace(put=lambda *_: False))
    with chat.db.connect() as con:
        for table in ("chat_materials", "chat_material_photos", "chat_reply_context"):
            assert not con.execute(f"SELECT 1 FROM {table} WHERE inbound=?", (key,)).fetchone()


@pytest.mark.parametrize("interruption", ["new", "revoked", "expired", "wrong_bot", "none"])
def test_file_delivery_rechecks_scope_and_never_double_sends(tmp_path, interruption):
    chat, binding = enroll(tmp_path)
    task = receive(tmp_path, chat, "finish", "成稿")
    assign(chat, task)
    artifact = make_word(tmp_path, task)
    chat.reply(task, "工作总结", bot="other" if interruption == "wrong_bot" else "intake", file_artifact=artifact)
    chat.reply(task, "重复完成", bot="intake", file_artifact=artifact)
    rid = identity("reply", task, "final")
    if interruption == "new":
        receive(tmp_path, chat, "reset", "新对话")
    elif interruption == "revoked":
        chat.configure(binding, "app", "owner", ["other"], channel="weixin")
    elif interruption == "expired":
        with chat.db.write() as con:
            con.execute("UPDATE chat_inbox SET expires=0 WHERE id=?", (task,))
    sent = []

    async def transport(credentials, content, *, reply_to, sequence, context_token, document, before_send):
        assert credentials[2] == "owner" and reply_to == "finish" and sequence == 1
        assert context_token == "context-finish"
        assert document.filename == "工作总结.docx"
        before_send()
        sent.extend(p.text for p in Document(BytesIO(document.content)).paragraphs)
        return "platform-receipt"

    ready = SimpleNamespace(take=lambda: (rid, 0))
    for _ in range(2):
        assert take_and_send(tmp_path, ready, {"weixin": (PROVIDER, transport)}, lane="replies")
    assert sent == (["原微信会话的成果"] if interruption == "none" else [])
    with chat.db.connect() as con:
        state = con.execute("SELECT state FROM deliveries WHERE id=?", (rid,)).fetchone()[0]
    assert state == ("accepted" if interruption == "none" else "cancelled")


def test_foreign_task_file_id_cannot_be_delivered(tmp_path):
    chat, _ = enroll(tmp_path)
    enroll(tmp_path, "colleague")
    foreign = receive(tmp_path, chat, "write", "其他人的工作总结", peer="colleague")
    mine = receive(tmp_path, chat, "write", "我的工作总结")
    assign(chat, foreign)
    assign(chat, mine)
    chat.reply(mine, "文件", bot="intake", file_artifact=make_word(tmp_path, foreign))
    rid = identity("reply", mine, "final")

    async def no_file(*_, **__):
        pytest.fail("其他人的文件离开了本机会话")

    assert take_and_send(tmp_path, SimpleNamespace(take=lambda: (rid, 0)), {"weixin": (PROVIDER, no_file)}, lane="replies")
    with Notifications(tmp_path).db.connect() as con:
        result = con.execute("SELECT state,error FROM deliveries WHERE id=?", (rid,)).fetchone()
    assert tuple(result) == ("failed", "reply_document_unavailable")


def test_reset_during_file_preparation_stops_transport(tmp_path, monkeypatch):
    chat, _ = enroll(tmp_path)
    task = receive(tmp_path, chat, "write", "成稿")
    assign(chat, task)
    chat.reply(task, "工作总结", bot="intake", file_artifact=make_word(tmp_path, task))
    rid = identity("reply", task, "final")
    read = ArtifactStore.read

    def reset_after_read(store, *args, **kwargs):
        result = read(store, *args, **kwargs)
        receive(tmp_path, chat, "reset", "/new")
        return result

    monkeypatch.setattr(ArtifactStore, "read", reset_after_read)
    assert take_and_send(tmp_path, SimpleNamespace(take=lambda: (rid, 0)),
                        {"weixin": (PROVIDER, lambda *_: pytest.fail("sent after reset"))}, lane="replies")
    with chat.db.connect() as con:
        assert con.execute("SELECT state FROM deliveries WHERE id=?", (rid,)).fetchone()[0] == "cancelled"
