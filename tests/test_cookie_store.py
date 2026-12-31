"""Cookie 解析与 Cookie 池单元测试。"""
from __future__ import annotations

import time

from app.core.cookie_store import (
    STATUS_ACTIVE,
    STATUS_COOLDOWN,
    STATUS_INVALID,
    CookieManager,
    apply_set_cookie,
    parse_cookie_string,
    serialize_cookie_string,
    session_key,
    split_cookie_input,
)


def test_parse_and_serialize_cookie_string():
    cookie = " a1=abc; web_session=xyz=1==; Path=/; HttpOnly; unread=%7B%22a%22%3A1%7D "
    mapping = parse_cookie_string(cookie)
    assert mapping == {"a1": "abc", "web_session": "xyz=1==", "unread": "%7B%22a%22%3A1%7D"}
    assert serialize_cookie_string(mapping) == "a1=abc; web_session=xyz=1==; unread=%7B%22a%22%3A1%7D"
    assert parse_cookie_string("") == {}
    assert parse_cookie_string(None) == {}


def test_split_cookie_input():
    raw = "a=1; a1=dev1; web_session=s1\nb=2; a1=dev2; web_session=s2 || c=3; a1=dev3"
    parts = split_cookie_input(raw)
    assert len(parts) == 3
    assert parts[0] == "a=1; a1=dev1; web_session=s1"
    assert parts[2] == "c=3; a1=dev3"
    assert split_cookie_input("  || \n ") == []


def test_apply_set_cookie_update_and_delete():
    cookie = "a1=abc; web_session=old; gone=1; temp=2"
    headers = [
        "web_session=new; Path=/; HttpOnly; Max-Age=2592000",
        "a1=abc; Path=/; Expires=Wed, 21 Oct 2099 07:28:00 GMT",
        "gone=; Max-Age=0; Path=/",
        "temp=2; Expires=Wed, 21 Oct 2015 07:28:00 GMT",
        "extra=hello; Path=/",
    ]
    result = apply_set_cookie(cookie, headers)
    mapping = parse_cookie_string(result)
    assert mapping["web_session"] == "new"
    assert mapping["extra"] == "hello"
    assert "gone" not in mapping
    assert "temp" not in mapping
    # 原 cookie 未被修改
    assert "web_session=old" in cookie


def test_session_key_prefers_web_session():
    key1 = session_key("a1=dev1; web_session=s1")
    key2 = session_key("a1=dev2; web_session=s1; extra=1")
    assert key1 == key2 == "web_session:s1"
    assert session_key("a1=dev1; foo=bar") == "a1:dev1"
    assert session_key("foo=bar").startswith("fp:")


def test_pool_keeps_multiple_active_sessions_on_same_device(tmp_path):
    manager = CookieManager(tmp_path / "cookies.json", [])
    first, created1 = manager.upsert("a1=dev1; web_session=s1")
    second, created2 = manager.upsert("a1=dev1; web_session=s2")
    assert created1 is True and created2 is True
    assert first.id != second.id
    assert manager.counts()["active"] == 2


def test_pool_rotation_and_status(tmp_path):
    store = tmp_path / "data" / "cookies.json"
    manager = CookieManager(store, ["a=1; a1=dev1; web_session=s1 || a=2; a1=dev2; web_session=s2"])
    assert manager.counts() == {"total": 2, "active": 2, "cooldown": 0, "invalid": 0}

    first = manager.acquire()
    second = manager.acquire()
    assert first is not None and second is not None
    assert {first.cookie, second.cookie} == {
        "a=1; a1=dev1; web_session=s1",
        "a=2; a1=dev2; web_session=s2",
    }

    # 失效一个后只返回另一个
    manager.record_failure(first.id, permanent=True, detail="login_redirect")
    nxt = manager.acquire()
    assert nxt is not None and nxt.id == second.id
    assert manager.acquire(exclude={second.id}) is None

    # 持久化：重新加载后状态仍在
    reloaded = CookieManager(store)
    statuses = {entry.id: entry.status for entry in reloaded.list_entries()}
    assert statuses[first.id] == STATUS_INVALID
    assert statuses[second.id] == STATUS_ACTIVE

    manager.record_success(second.id)
    entry = manager.get(second.id)
    assert entry is not None and entry.last_ok is not None and entry.fail_count == 0


def test_pool_cooldown_expires(tmp_path):
    manager = CookieManager(tmp_path / "cookies.json", ["a1=dev1; web_session=s1"], cooldown_seconds=0.05, risk_cooldown_seconds=1)
    entry = manager.acquire()
    assert entry is not None
    manager.record_failure(entry.id, cooldown=0.05, detail="parse_no_note")
    assert manager.acquire() is None
    assert manager.counts()["cooldown"] == 1
    time.sleep(0.08)
    assert manager.acquire() is not None
    assert manager.counts()["active"] == 1


def test_pool_upsert_dedupe_and_update(tmp_path):
    manager = CookieManager(tmp_path / "cookies.json", [])
    entry, created = manager.upsert("a1=dev1; web_session=s1", source="api")
    assert created is True
    manager.record_failure(entry.id, permanent=True, detail="login_redirect")
    # 同一设备重新登录（web_session 变化）：更新原有槽位并恢复 active
    entry2, created2 = manager.upsert("a1=dev1; web_session=s2; extra=1", source="browser")
    assert created2 is False
    assert entry2.id == entry.id
    assert entry2.status == STATUS_ACTIVE
    assert "web_session=s2" in entry2.cookie
    assert len(manager.list_entries()) == 1
    assert manager.counts()["total"] == 1


def test_env_seed_does_not_reactivate_unchanged_invalid_cookie(tmp_path):
    store = tmp_path / "cookies.json"
    first = CookieManager(store, ["a1=dev1; web_session=s1"])
    entry = first.acquire()
    first.record_failure(entry.id, permanent=True, detail="login_redirect")

    # 重启后 .env 中仍是同一个失效 Cookie：保持 invalid，不应被反复激活重试
    reloaded = CookieManager(store, ["a1=dev1; web_session=s1"])
    assert reloaded.get(entry.id).status == STATUS_INVALID
    assert reloaded.acquire() is None

    # .env 中 Cookie 内容变了（例如用户更新了凭据）：重新激活
    updated = CookieManager(store, ["a1=dev1; web_session=s1; extra=new"])
    assert updated.get(entry.id).status == STATUS_ACTIVE
    assert updated.acquire() is not None


def test_pool_reload_from_external_writer(tmp_path):
    store = tmp_path / "cookies.json"
    service_side = CookieManager(store, ["a1=dev1; web_session=s1"])
    assert len(service_side.list_entries()) == 1

    script_side = CookieManager(store)
    script_side.upsert("a1=dev2; web_session=s2", source="browser-login")

    assert service_side.reload_if_changed() is True
    cookies = {entry.cookie for entry in service_side.list_entries()}
    assert "a1=dev2; web_session=s2" in cookies
    assert len(cookies) == 2


def test_pool_validation_mapping(tmp_path):
    manager = CookieManager(tmp_path / "cookies.json", ["a1=dev1; web_session=s1"], risk_cooldown_seconds=600)
    entry = manager.acquire()
    manager.record_validation(entry.id, False, "login_redirect")
    assert manager.get(entry.id).status == STATUS_INVALID

    entry2, _ = manager.upsert("a1=dev2; web_session=s2")
    manager.record_validation(entry2.id, False, "rate_limited_461")
    assert manager.get(entry2.id).status == STATUS_COOLDOWN

    entry3, _ = manager.upsert("a1=dev3; web_session=s3")
    manager.record_validation(entry3.id, False, "network_timeout")
    assert manager.get(entry3.id).status == STATUS_ACTIVE
    assert manager.get(entry3.id).last_error == "network_timeout"

    manager.record_validation(entry3.id, True, "logged_in")
    assert manager.get(entry3.id).status == STATUS_ACTIVE
    assert manager.get(entry3.id).fail_count == 0

    # 403 视为风控冷却，而不是永久失效
    entry4, _ = manager.upsert("a1=dev4; web_session=s4")
    manager.record_validation(entry4.id, False, "http_403")
    assert manager.get(entry4.id).status == STATUS_COOLDOWN


def test_summary_does_not_leak_cookie_values(tmp_path):
    manager = CookieManager(tmp_path / "cookies.json", ["a1=secret-device; web_session=supersecret"])
    summary = manager.summary()
    text = str(summary)
    assert "supersecret" not in text
    assert "secret-device" not in text
    assert summary["entries"][0]["has_web_session"] is True
    assert "web_session" in summary["entries"][0]["cookie_names"]
