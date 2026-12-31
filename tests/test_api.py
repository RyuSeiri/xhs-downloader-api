"""HTTP 接口层测试：验证端点兼容性、错误码、Cookie 脱敏与写接口权限。"""
from __future__ import annotations

from typing import Any, Dict, List

import httpx
import pytest

from app.api import routes
from app.core.cookie_store import CookieManager
from app.core.errors import TokenExpiredError
from app.main import create_app
from tests.helpers import NOTE_ID, make_settings

NOTE_URL = f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=tok123"
WORK = {
    "作品ID": NOTE_ID,
    "作品链接": NOTE_URL,
    "作品标题": "接口测试",
    "作品类型": "图文",
    "发布时间": "2023-11-15 06:13:20",
    "作者昵称": "作者",
    "作者ID": "u1",
    "下载地址": ["https://img.example/1.jpg"],
}


class FakeService:
    def __init__(self, tmp_path, **settings_overrides: Any) -> None:
        self.settings = make_settings(tmp_path, **settings_overrides)
        self.pool = CookieManager(
            self.settings.cookie_store_path,
            env_cookies=["a1=dev1; web_session=s1"] if self.settings.COOKIE else [],
        )
        self.browser = None
        self.extract_calls: List[Dict[str, Any]] = []
        self.maintenance_calls: List[bool] = []

    async def extract(self, **kwargs: Any):
        self.extract_calls.append(kwargs)
        url = kwargs["url"]
        cookie = kwargs.get("cookie")
        if "fail-token" in url or "fail" in url:
            raise TokenExpiredError("xsec_token 已过期")
        if "boom" in url:
            raise RuntimeError("unexpected")
        if cookie:
            return [{**WORK, "自定义Cookie": True}]
        return [WORK]

    async def add_cookie(self, cookie: str, *, source: str = "api", validate: bool = True, proxy=None):
        entry, created = self.pool.upsert(cookie, source=source)
        return {
            "id": entry.id,
            "status": entry.status,
            "created": created,
            "validation": "logged_in" if validate else "not_validated",
            "valid": bool(validate),
        }

    async def run_maintenance(self, *, browser_refresh: bool = True):
        self.maintenance_calls.append(browser_refresh)
        return {"checked": 1, "valid": 1, "not_valid": 0, "browser_refresh": "disabled"}


def make_client(app, **kwargs: Any) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, **kwargs)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
def app_with_service(tmp_path, monkeypatch):
    app = create_app()
    service = FakeService(tmp_path, COOKIE="a1=dev1; web_session=s1", ADMIN_API_KEY=None)
    app.state.xhs_service = service
    monkeypatch.setattr(routes, "settings", service.settings)
    return app, service


async def test_health_and_config_endpoints(app_with_service):
    app, service = app_with_service
    async with make_client(app) as client:
        health = await client.get("/api/v1/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "healthy"
        assert body["cookies"]["active"] == 1

        config = await client.get("/api/v1/config")
        assert config.status_code == 200
        text = config.text
        assert "web_session" not in text
        assert config.json()["cookie_pool"]["total"] == 1


async def test_detail_success_redacts_cookie(app_with_service):
    app, service = app_with_service
    async with make_client(app) as client:
        response = await client.post(
            "/api/v1/xhs/detail",
            json={"url": NOTE_URL, "cookie": "a1=mysecret; web_session=topsecret", "download": False},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["作品ID"] == NOTE_ID
    assert body["params"]["cookie"] == "***"
    assert "topsecret" not in response.text
    assert service.extract_calls[0]["cookie"] == "a1=mysecret; web_session=topsecret"


async def test_detail_error_returns_json_error_without_demo_data(app_with_service):
    app, _ = app_with_service
    async with make_client(app) as client:
        response = await client.post(
            "/api/v1/xhs/detail",
            json={"url": NOTE_URL + "&fail-token=1", "cookie": "a1=secret"},
        )
    assert response.status_code == 404
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == "XSEC_TOKEN_INVALID"
    assert body["data"] is None
    assert body["params"]["cookie"] == "***"
    assert "a1=secret" not in response.text
    assert "demo" not in response.text.lower()


async def test_detail_unexpected_error_returns_500(app_with_service):
    app, _ = app_with_service
    async with make_client(app) as client:
        response = await client.post("/api/v1/xhs/detail", json={"url": NOTE_URL + "&boom=1"})
    assert response.status_code == 500
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == "INTERNAL_ERROR"


async def test_batch_accepts_urls_object_and_reports_partial_failures(app_with_service):
    app, service = app_with_service
    async with make_client(app) as client:
        response = await client.post(
            "/api/v1/xhs/batch",
            json={"urls": [NOTE_URL, NOTE_URL + "&fail=1"], "download": False},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["failed"] == 1
    assert body["success"] is False
    assert len(body["data"]) == 1
    assert body["errors"][0]["error_code"] == "XSEC_TOKEN_INVALID"
    assert len(service.extract_calls) == 2


async def test_batch_rejects_empty_and_too_many(app_with_service, monkeypatch):
    app, _ = app_with_service
    monkeypatch.setattr(routes.settings, "BATCH_MAX_ITEMS", 2)
    async with make_client(app) as client:
        empty = await client.post("/api/v1/xhs/batch", json={"urls": []})
        assert empty.status_code == 422
        too_many = await client.post(
            "/api/v1/xhs/batch",
            json={"urls": [NOTE_URL, NOTE_URL, NOTE_URL]},
        )
        assert too_many.status_code == 400


async def test_cookie_status_is_public_and_sanitized(app_with_service):
    app, _ = app_with_service
    async with make_client(app) as client:
        response = await client.get("/api/v1/cookies/status")
    assert response.status_code == 200
    assert "s1" not in response.text
    assert response.json()["total"] == 1


async def test_cookie_import_requires_admin_key_when_configured(app_with_service, monkeypatch):
    app, _ = app_with_service
    monkeypatch.setattr(routes.settings, "ADMIN_API_KEY", "super-secret-key")
    async with make_client(app) as client:
        no_key = await client.post("/api/v1/cookies", json={"cookie": "a1=dev2; web_session=s2"})
        assert no_key.status_code == 401
        wrong = await client.post(
            "/api/v1/cookies",
            json={"cookie": "a1=dev2; web_session=s2"},
            headers={"X-API-Key": "wrong"},
        )
        assert wrong.status_code == 401
        ok = await client.post(
            "/api/v1/cookies",
            json={"cookie": "a1=dev2; web_session=s2"},
            headers={"X-API-Key": "super-secret-key"},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["cookie"]["created"] is True
        assert body["cookie"]["valid"] is True
        assert "s2" not in ok.text
        # 未带 key 调用 refresh 同样被拒绝
        refresh_denied = await client.post("/api/v1/cookies/refresh", json={})
        assert refresh_denied.status_code == 401
        refresh_ok = await client.post(
            "/api/v1/cookies/refresh",
            json={"refresh_browser": False},
            headers={"X-API-Key": "super-secret-key"},
        )
        assert refresh_ok.status_code == 200


async def test_cookie_writes_only_from_loopback_without_admin_key(app_with_service):
    app, service = app_with_service
    async with make_client(app, client=("203.0.113.9", 12345)) as remote:
        denied = await remote.post("/api/v1/cookies", json={"cookie": "a1=dev2; web_session=s2"})
        assert denied.status_code == 403
        status = await remote.get("/api/v1/cookies/status")
        assert status.status_code == 200

    async with make_client(app) as local:
        ok = await local.post("/api/v1/cookies", json={"cookie": "a1=dev2; web_session=s2"})
        assert ok.status_code == 200
        assert len(service.pool.list_entries()) == 2
        bad = await local.post("/api/v1/cookies", json={"cookie": ";;;"})
        assert bad.status_code == 400
        refresh = await local.post("/api/v1/cookies/refresh", json={})
        assert refresh.status_code == 200
        assert service.maintenance_calls == [True]


async def test_legacy_test_endpoints_still_work(app_with_service):
    app, _ = app_with_service
    async with make_client(app) as client:
        echo = await client.post("/api/v1/test/echo", params={"message": "hi"})
        assert echo.status_code == 200
        assert "hi" in echo.json()["message"]
        demo = await client.post("/api/v1/test/xhs-demo")
        assert demo.status_code == 200
        assert demo.json()["data"]["作品ID"] == "demo_123456"
