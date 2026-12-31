"""XHSService 行为测试：用 httpx.MockTransport 模拟上游，不访问真实小红书。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.core.browser import BrowserResult, BrowserUnavailableError
from app.core.errors import (
    InvalidLinkError,
    LoginRequiredError,
    ParseError,
    RiskControlError,
    TokenExpiredError,
)
from app.core.xhs_service import XHSService
from tests.helpers import NOTE_ID, OTHER_NOTE_ID, image_note, make_settings, state_page, video_note

NOTE_URL = f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=tok123&xsec_source=pc_share"
LOGIN_HTML = state_page(logged_in=False)
NOT_FOUND_STATE = {"note": {"noteDetailMap": {"undefined": {"note": {}}}}}


class FakeBrowser:
    def __init__(self, result=None, exc=None, *, profile_ready=True):
        self.result = result
        self.exc = exc
        self._profile_ready = profile_ready
        self.fetch_calls = []
        self.refresh_calls = 0
        self.closed = False

    @property
    def profile_ready(self):
        return self._profile_ready

    async def fetch_state(self, url, cookie=None):
        self.fetch_calls.append((url, cookie))
        if self.exc is not None:
            raise self.exc
        return self.result

    async def refresh_from_profile(self):
        self.refresh_calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result

    async def close(self):
        self.closed = True


def mock_transport(handler):
    return httpx.MockTransport(handler)


def response(request, status=200, *, text=None, json_body=None, headers=None, content=None):
    if json_body is not None:
        return httpx.Response(status, json=json_body, headers=headers, request=request)
    if content is not None:
        return httpx.Response(status, content=content, headers=headers, request=request)
    return httpx.Response(status, text=text or "", headers=headers, request=request)


async def test_success_parses_note_and_persists_set_cookie(tmp_path):
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["cookie"] = request.headers.get("cookie", "")
        seen["accept"] = request.headers.get("accept", "")
        seen["ua"] = request.headers.get("user-agent", "")
        return response(
            request,
            text=state_page(video_note()),
            headers=[("set-cookie", "web_session=renewed; Path=/; HttpOnly; Max-Age=2592000")],
        )

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=old")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        work = await service.get_work_data(NOTE_URL)
        assert work["作品ID"] == NOTE_ID
        assert work["作品类型"] == "视频"
        assert work["下载地址"] == ["https://video.example/high.mp4"]
        assert "text/html" in seen["accept"]  # 页面请求应使用文档型 Accept，而不是 application/json
        assert "web_session=old" in seen["cookie"]
        assert "Chrome/" in seen["ua"]
        entries = service.pool.list_entries()
        assert len(entries) == 1
        assert entries[0].cookie == "a1=dev1; web_session=renewed"
        assert entries[0].last_ok is not None
        assert entries[0].status == "active"
    finally:
        await service.close()


async def test_invalid_cookie_rotates_to_next_cookie(tmp_path):
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "")
        calls.append((request.url.path, cookie))
        if request.url.path == "/login":
            return response(request, text=LOGIN_HTML)
        if "web_session=old" in cookie:
            return response(
                request,
                status=302,
                headers={"Location": "https://www.xiaohongshu.com/login?redirectPath=%2Fexplore"},
            )
        if "web_session=good" in cookie:
            return response(request, text=state_page(video_note()))
        return response(request, status=403)

    settings = make_settings(
        tmp_path,
        COOKIE="a1=dev1; web_session=old || a1=dev2; web_session=good",
    )
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        work = await service.get_work_data(NOTE_URL)
        assert work["作品ID"] == NOTE_ID
        entries = {("old" if "old" in e.cookie else "good"): e for e in service.pool.list_entries()}
        assert entries["old"].status == "invalid"
        assert entries["old"].last_error == "login_redirect"
        assert entries["good"].status == "active"
        assert entries["good"].last_ok is not None
        # 顺序：old 请求 -> 重定向到登录页 -> good 请求
        assert [c[0] for c in calls] == ["/explore/" + NOTE_ID, "/login", "/explore/" + NOTE_ID]
        assert "web_session=old" in calls[1][1]  # 重定向到登录页时仍携带 Cookie
    finally:
        await service.close()


async def test_http_461_stops_immediately_without_retry_storm(tmp_path):
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return response(request, status=461, text="security verification")

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1 || a1=dev2; web_session=s2", RISK_COOLDOWN=1800)
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        with pytest.raises(RiskControlError) as exc_info:
            await service.get_work_data(NOTE_URL)
        assert len(calls) == 1  # 461 不重试、不轮换，保护账号
        assert exc_info.value.retry_after == 1800
        entries = service.pool.list_entries()
        assert entries[0].status == "cooldown"
        assert entries[1].status == "active"
        assert entries[0].last_error == "http_461"
    finally:
        await service.close()


async def test_http_406_token_expired_does_not_blame_cookie(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        return response(request, status=406, text="token expired")

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        with pytest.raises(TokenExpiredError) as exc_info:
            await service.get_work_data(NOTE_URL)
        assert exc_info.value.code == "XSEC_TOKEN_INVALID"
        entry = service.pool.list_entries()[0]
        assert entry.status == "active"
        assert entry.fail_count == 0
    finally:
        await service.close()


async def test_js_404_page_with_http_200_raises_token_error(tmp_path):
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.startswith("/explore/"):
            return response(
                request,
                status=302,
                headers={"Location": "/404?source=/404/sec_abc&error_code=300031"},
            )
        if request.url.path.startswith("/404"):
            return response(request, text=state_page(logged_in=False, extra_state=NOT_FOUND_STATE))
        return response(request, status=500)

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        with pytest.raises(TokenExpiredError) as exc_info:
            await service.get_work_data(NOTE_URL)
        assert "xsec_token" in str(exc_info.value)
        assert calls[0].startswith("/explore/")
        assert calls[1].startswith("/404")
        # Cookie 本身没有问题，不应被标记失效
        assert service.pool.list_entries()[0].status == "active"
    finally:
        await service.close()


async def test_short_link_is_resolved_and_token_preserved(tmp_path):
    calls = []
    target = f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID}?xsec_token=from_short&xsec_source=app_share"

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "xhslink.com":
            return response(request, status=302, headers={"Location": target})
        if request.url.host == "www.xiaohongshu.com" and request.url.path.startswith("/discovery/item/"):
            assert "xsec_token=from_short" in str(request.url)
            return response(request, text=state_page(video_note()))
        return response(request, status=404)

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        work = await service.get_work_data("复制本条信息 http://xhslink.com/a/AbC123，打开【小红书】查看")
        assert work["作品ID"] == NOTE_ID
        assert len(calls) == 2
        assert calls[1] == target
    finally:
        await service.close()


async def test_short_link_without_redirect_is_invalid(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        return response(request, text="<html><body>nothing here</body></html>")

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        with pytest.raises(InvalidLinkError):
            await service.get_work_data("http://xhslink.com/a/badlink")
    finally:
        await service.close()


async def test_transient_503_is_retried_then_succeeds(tmp_path):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return response(request, status=503, text="busy")
        return response(request, text=state_page(video_note()))

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1", MAX_RETRY=3)
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        work = await service.get_work_data(NOTE_URL)
        assert work["作品ID"] == NOTE_ID
        assert calls == 2
    finally:
        await service.close()


async def test_unparseable_page_raises_parse_error_not_demo_data(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        return response(request, text="<html><body>captcha</body></html>")

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        with pytest.raises(ParseError):
            await service.get_work_data(NOTE_URL)
        entry = service.pool.list_entries()[0]
        assert entry.status == "cooldown"
        assert entry.last_error == "parse_no_note"
    finally:
        await service.close()


async def test_no_cookie_public_page_can_still_be_fetched(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("cookie", "") == ""
        return response(request, text=state_page(image_note()))

    settings = make_settings(tmp_path, COOKIE=None)
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        work = await service.get_work_data(NOTE_URL)
        assert work["作品类型"] == "图集"
    finally:
        await service.close()


async def test_no_cookie_login_wall_raises_login_required(tmp_path):
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.startswith("/explore/"):
            return response(request, status=302, headers={"Location": "/login?redirectPath=%2Fexplore"})
        return response(request, text=LOGIN_HTML)

    settings = make_settings(tmp_path, COOKIE=None)
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        with pytest.raises(LoginRequiredError) as exc_info:
            await service.get_work_data(NOTE_URL)
        assert "Cookie" in str(exc_info.value)
        # 无 Cookie 时只尝试一轮（note 请求 + 登录页），不会无限循环
        assert calls == ["/explore/" + NOTE_ID, "/login"]
    finally:
        await service.close()


async def test_cross_domain_redirect_keeps_cookie_header(tmp_path):
    rednote_cookie = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.xiaohongshu.com":
            return response(
                request,
                status=302,
                headers={"Location": f"https://www.rednote.com/explore/{NOTE_ID}?xsec_token=tok123"},
            )
        if request.url.host == "www.rednote.com":
            rednote_cookie.append(request.headers.get("cookie", ""))
            return response(request, text=state_page(video_note()))
        return response(request, status=404)

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        work = await service.get_work_data(NOTE_URL)
        assert work["作品ID"] == NOTE_ID
        assert rednote_cookie and "web_session=s1" in rednote_cookie[0]
    finally:
        await service.close()


async def test_browser_fallback_used_when_http_has_no_state(tmp_path):
    browser_state = {
        "user": {"loggedIn": True},
        "note": {"noteDetailMap": {NOTE_ID: {"note": image_note()}}},
    }
    fake_browser = FakeBrowser(
        result=BrowserResult(
            state=browser_state,
            final_url=NOTE_URL,
            cookies="a1=dev9; web_session=from_browser",
            logged_in=True,
        )
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return response(request, text="<html><body>captcha / js shell</body></html>")

    settings = make_settings(
        tmp_path,
        COOKIE="a1=dev1; web_session=s1",
        BROWSER_ENABLED=True,
        BROWSER_FALLBACK=True,
    )
    service = XHSService(settings, browser=fake_browser, transport=mock_transport(handler))
    try:
        work = await service.get_work_data(NOTE_URL)
        assert work["作品类型"] == "图集"
        assert fake_browser.fetch_calls[0][0] == NOTE_URL
        assert fake_browser.fetch_calls[0][1] == "a1=dev1; web_session=s1"
        entries = {("dev9" if "dev9" in e.cookie else "dev1"): e for e in service.pool.list_entries()}
        assert entries["dev9"].status == "active"
        assert entries["dev9"].last_ok is not None
    finally:
        await service.close()


async def test_browser_unavailable_degrades_gracefully(tmp_path):
    fake_browser = FakeBrowser(exc=BrowserUnavailableError("Playwright 未安装"))

    async def handler(request: httpx.Request) -> httpx.Response:
        return response(request, text="<html><body>captcha</body></html>")

    settings = make_settings(
        tmp_path,
        COOKIE="a1=dev1; web_session=s1",
        BROWSER_ENABLED=True,
        BROWSER_FALLBACK=True,
        MAX_RETRY=0,
    )
    service = XHSService(settings, browser=fake_browser, transport=mock_transport(handler))
    try:
        with pytest.raises(ParseError):
            await service.get_work_data(NOTE_URL)
        assert len(fake_browser.fetch_calls) == 1
    finally:
        await service.close()


async def test_validate_cookie_string(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "")
        if request.url.path == "/login":
            return response(request, text=LOGIN_HTML)
        if "web_session=good" in cookie:
            return response(request, text=state_page(video_note()))
        if "web_session=old" in cookie:
            return response(request, status=302, headers={"Location": "/login?redirectPath=%2Fexplore"})
        return response(request, text=state_page(logged_in=False))

    settings = make_settings(tmp_path, COOKIE=None)
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        assert await service.validate_cookie_string("a1=x; web_session=good") == (True, "logged_in")
        assert await service.validate_cookie_string("a1=x; web_session=old") == (False, "login_redirect")
        assert await service.validate_cookie_string("a1=x") == (False, "not_logged_in")
    finally:
        await service.close()


async def test_maintenance_validates_and_refreshes_from_browser(tmp_path):
    async def handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "")
        if "web_session=refreshed" in cookie:
            return response(request, text=state_page(logged_in=True))
        return response(request, status=302, headers={"Location": "/login?redirectPath=%2Fexplore"})

    async def login_handler(request: httpx.Request) -> httpx.Response:
        return response(request, text=LOGIN_HTML)

    async def handler_with_login(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            return response(request, text=LOGIN_HTML)
        return await handler(request)

    fake_browser = FakeBrowser(
        result=BrowserResult(
            state={"user": {"loggedIn": True}},
            final_url="https://www.xiaohongshu.com/explore",
            cookies="a1=dev1; web_session=refreshed",
            logged_in=True,
        )
    )
    settings = make_settings(
        tmp_path,
        COOKIE="a1=dev1; web_session=old",
        BROWSER_ENABLED=True,
        BROWSER_AUTO_REFRESH=True,
        RISK_COOLDOWN=1800,
    )
    service = XHSService(settings, browser=fake_browser, transport=mock_transport(handler_with_login))
    try:
        report = await service.run_maintenance()
        assert report["checked"] == 1
        assert report["valid"] == 0
        assert report["browser_refresh"] == "updated"  # 同一 a1 槽位被刷新
        entries = service.pool.list_entries()
        assert len(entries) == 1
        assert entries[0].cookie == "a1=dev1; web_session=refreshed"
        assert entries[0].status == "active"
        assert entries[0].last_ok is not None
        assert report["counts"]["active"] == 1
        assert fake_browser.refresh_calls == 1

        # 再跑一次：Cookie 已有效，浏览器刷新仍为 updated
        report2 = await service.run_maintenance()
        assert report2["valid"] == 1
        assert report2["browser_refresh"] == "updated"
    finally:
        await service.close()


async def test_download_files_and_skip(tmp_path):
    img_calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.xiaohongshu.com":
            return response(request, text=state_page(image_note(count=2)))
        if request.url.host == "img.example":
            img_calls.append(str(request.url))
            assert "img.example" in request.headers.get("referer", "") or "xiaohongshu.com" in request.headers.get("referer", "")
            return response(request, content=b"fakejpeg-bytes", headers={"content-type": "image/jpeg"})
        return response(request, status=404)

    settings = make_settings(tmp_path, COOKIE="a1=dev1; web_session=s1")
    service = XHSService(settings, transport=mock_transport(handler))
    try:
        works = await service.extract(NOTE_URL, download=True, index=[1])
        work = works[0]
        assert work["下载状态"] == "成功"
        assert len(work["下载文件"]) == 1
        saved = Path(work["下载文件"][0])
        assert saved.exists() and saved.read_bytes() == b"fakejpeg-bytes"
        assert saved.parent.name == f"图文标题_{NOTE_ID}"
        assert saved.parent.parent.name == "作者2"
        assert saved.name.endswith("_01.jpg")
        assert len(img_calls) == 1

        # skip=True：已存在同名文件时不重复下载
        works2 = await service.extract(NOTE_URL, download=True, index=[1], skip=True)
        assert works2[0]["下载状态"] == "成功"
        assert len(img_calls) == 1
    finally:
        await service.close()


def test_select_download_urls_and_extensions(tmp_path):
    settings = make_settings(tmp_path)
    work = {
        "作品类型": "图集",
        "图片地址": ["https://a/1.jpg", "https://a/2.jpg", "https://a/3.jpg"],
        "下载地址": ["https://a/1.jpg", "https://a/2.jpg", "https://a/3.jpg"],
    }
    assert XHSService._select_download_urls(work, None) == work["图片地址"]
    assert XHSService._select_download_urls(work, [2]) == ["https://a/2.jpg"]
    assert XHSService._select_download_urls(work, ["1-2", "3", 9, "bad"]) == [
        "https://a/1.jpg",
        "https://a/2.jpg",
        "https://a/3.jpg",
    ]
    video_work = {"作品类型": "视频", "下载地址": ["https://v/a.mp4"], "图片地址": ["https://img/cover.jpg"]}
    assert XHSService._select_download_urls(video_work, [1]) == ["https://v/a.mp4"]
    assert XHSService._default_extension("https://cdn/x.MP4?sign=1", "图文") == ".mp4"
    assert XHSService._default_extension("https://cdn/note_style", "图文") == ".jpg"
    assert XHSService._default_extension("https://cdn/note_style", "视频") == ".mp4"
