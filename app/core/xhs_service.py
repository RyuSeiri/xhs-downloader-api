"""XHS API 服务核心处理类。

相比旧版的主要变化：
- 真正解析 window.__INITIAL_STATE__ 并映射出作品字段（旧版解析后总是返回演示数据）
- 多 Cookie 池 + 失败冷却 / 失效剔除 / Set-Cookie 写回
- 短链解析、跨域名重定向（xiaohongshu.com <-> rednote.com）时保留 Cookie
- 全局限速 + 并发上限 + 指数退避重试
- HTTP 461/429 风控快速失败并冷却，避免越重试越容易封号
- 可选 Playwright 浏览器兜底与 Cookie 自动刷新
"""
from __future__ import annotations

import asyncio
import html as html_lib
import os
import random
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

try:  # 可选，缺失时退化为同步写入
    import aiofiles
except ImportError:  # pragma: no cover
    aiofiles = None  # type: ignore[assignment]

from app.core.browser import (
    BrowserManager,
    BrowserProfileNotReady,
    BrowserResult,
    BrowserUnavailableError,
)
from app.core.config import Settings
from app.core.cookie_store import (
    CookieEntry,
    CookieManager,
    apply_set_cookie,
    normalize_cookie,
    split_cookie_input,
)
from app.core.errors import (
    InvalidLinkError,
    LoginRequiredError,
    NoteNotFoundError,
    ParseError,
    RiskControlError,
    TokenExpiredError,
    UpstreamError,
    XHSError,
)
from app.core.logger import logger
from app.core.parsing import (
    build_work_data,
    extract_initial_state,
    extract_links as parse_links,
    extract_note_id,
    find_note,
    has_xsec_token,
    is_login_url,
    is_not_found_url,
    is_short_link,
    is_supported_link,
    logged_in_from_state,
    sanitize_filename,
)

_EXT_BY_CONTENT_TYPE = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
}
_URL_EXT_RE = re.compile(r"\.(mp4|mov|m4v|webm|jpg|jpeg|png|webp|gif|heic)$", re.IGNORECASE)
_SHORT_REDIRECT_PATTERNS = (
    r'<link[^>]+rel=["\']canonical["\'][^>]*href=["\']([^"\']+)["\']',
    r'<link[^>]+href=["\']([^"\']+)["\'][^>]*rel=["\']canonical["\']',
    r'<meta[^>]+http-equiv=["\']refresh["\'][^>]*content=["\'][^"\']*url=([^"\';>\s]+)',
    r'<meta[^>]+property=["\']og:url["\'][^>]*content=["\']([^"\']+)["\']',
    r'location\.(?:replace|assign)\(\s*["\']([^"\']+)["\']',
    r'(?:window\.)?location(?:\.href)?\s*=\s*["\']([^"\']+)["\']',
)


@dataclass
class ResolvedLink:
    url: str
    note_id: str


def _dedupe(urls: List[str]) -> List[str]:
    result: List[str] = []
    seen = set()
    for url in urls:
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


class XHSService:
    """小红书服务类。"""

    def __init__(
        self,
        settings: Settings,
        *,
        pool: Optional[CookieManager] = None,
        browser: Optional[BrowserManager] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.settings = settings
        self.timeout = float(settings.TIMEOUT)
        self.max_retry = max(0, int(settings.MAX_RETRY))
        self.proxy_default = settings.PROXY
        self._transport = transport

        self.pool = pool or CookieManager(
            settings.cookie_store_path,
            env_cookies=split_cookie_input(settings.COOKIE),
            cooldown_seconds=settings.COOKIE_COOLDOWN,
            risk_cooldown_seconds=settings.RISK_COOLDOWN,
            logger=logger,
        )
        if browser is not None:
            self.browser: Optional[BrowserManager] = browser
        elif settings.BROWSER_ENABLED and (settings.BROWSER_FALLBACK or settings.BROWSER_AUTO_REFRESH):
            self.browser = BrowserManager(
                profile_dir=settings.browser_profile_path,
                proxy=settings.PROXY,
                headless=settings.BROWSER_HEADLESS,
                timeout=settings.BROWSER_TIMEOUT,
                user_agent=settings.USER_AGENT,
                home_url=settings.home_url,
                logger=logger,
            )
        else:
            self.browser = None

        self._clients: Dict[Optional[str], httpx.AsyncClient] = {}
        self._semaphore = asyncio.Semaphore(max(1, int(settings.MAX_CONCURRENCY)))
        self._throttle_lock = asyncio.Lock()
        self._next_request_at = 0.0
        self._background_task: Optional[asyncio.Task] = None
        self._closed = False

    # ------------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        self._closed = False
        self.pool.reload_if_changed()
        counts = self.pool.counts()
        logger.info(
            f"Cookie 池: 共 {counts['total']} 个 | 可用 {counts['active']} | "
            f"冷却 {counts['cooldown']} | 失效 {counts['invalid']}"
        )
        if counts["total"] == 0:
            logger.warning(
                "当前没有任何 Cookie：若请求被重定向到登录页，请配置 COOKIE，"
                "或运行 python scripts/browser_login.py 登录后自动写入 Cookie 池"
            )
        if self.settings.COOKIE_CHECK_INTERVAL > 0 and self._background_task is None:
            self._background_task = asyncio.create_task(
                self._maintenance_loop(), name="xhs-cookie-maintenance"
            )

    async def close(self) -> None:
        self._closed = True
        task, self._background_task = self._background_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        for client in list(self._clients.values()):
            with suppress(Exception):
                await client.aclose()
        self._clients.clear()
        if self.browser is not None:
            with suppress(Exception):
                await self.browser.close()

    async def __aenter__(self) -> "XHSService":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def _maintenance_loop(self) -> None:
        try:
            await asyncio.sleep(max(0, int(self.settings.COOKIE_CHECK_DELAY)))
            while not self._closed:
                try:
                    await self.run_maintenance()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.error(f"Cookie 后台维护任务异常: {type(exc).__name__}: {exc}")
                await asyncio.sleep(max(1, int(self.settings.COOKIE_CHECK_INTERVAL)))
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------ HTTP 基础
    def _resolve_proxy(self, proxy: Optional[str]) -> Optional[str]:
        candidate = proxy if proxy else self.proxy_default
        if isinstance(candidate, str):
            value = candidate.strip()
            if value and value.lower() not in ("null", "none"):
                return value
        return None

    def _get_client(self, proxy: Optional[str]) -> httpx.AsyncClient:
        key = self._resolve_proxy(proxy)
        client = self._clients.get(key)
        if client is None or client.is_closed:
            kwargs: Dict[str, Any] = {
                "timeout": httpx.Timeout(self.timeout, connect=min(10.0, self.timeout)),
                "follow_redirects": False,  # 手动跟随重定向，保证跨域名时 Cookie 不丢失
                "limits": httpx.Limits(max_connections=20, max_keepalive_connections=10),
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            elif key:
                kwargs["proxy"] = key  # httpx>=0.28: proxies 参数已移除
            client = httpx.AsyncClient(**kwargs)
            self._clients[key] = client
        return client

    async def _throttle(self) -> None:
        interval = float(self.settings.REQUEST_INTERVAL or 0)
        if interval <= 0:
            return
        async with self._throttle_lock:
            now = time.monotonic()
            wait = self._next_request_at - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_request_at = time.monotonic() + interval * random.uniform(0.8, 1.2)

    async def _send(
        self,
        method: str,
        url: str,
        *,
        headers: Dict[str, str],
        cookie: Optional[str] = None,
        proxy: Optional[str] = None,
        follow_redirects: bool = True,
        max_redirects: int = 5,
    ) -> httpx.Response:
        client = self._get_client(proxy)
        current_url = url
        current_method = method.upper()
        for _ in range(max_redirects + 1):
            request_headers = dict(headers)
            request_headers["Cookie"] = cookie or ""
            async with self._semaphore:
                await self._throttle()
                response = await client.request(
                    current_method, current_url, headers=request_headers, follow_redirects=False
                )
            if follow_redirects and response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    return response
                new_url = urljoin(str(response.url), location)
                await response.aclose()
                if response.status_code == 303 or (
                    response.status_code in (301, 302) and current_method not in ("GET", "HEAD")
                ):
                    current_method = "GET"
                current_url = new_url
                continue
            return response
        raise UpstreamError("重定向次数过多")

    def _page_headers(self, referer: Optional[str] = None) -> Dict[str, str]:
        user_agent = self.settings.USER_AGENT
        headers: Dict[str, str] = {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Upgrade-Insecure-Requests": "1",
            "Referer": referer or (self.settings.XHS_BASE_URL.rstrip("/") + "/"),
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
        }
        match = re.search(r"(?:Chrome|Chromium)/(\d+)", user_agent)
        if match:
            version = match.group(1)
            headers["sec-ch-ua"] = (
                f'"Chromium";v="{version}", "Not_A Brand";v="24", "Google Chrome";v="{version}"'
            )
            headers["sec-ch-ua-mobile"] = "?0"
            if "Windows" in user_agent:
                platform = "Windows"
            elif "Macintosh" in user_agent or "Mac OS" in user_agent:
                platform = "macOS"
            elif "Linux" in user_agent:
                platform = "Linux"
            else:
                platform = "Windows"
            headers["sec-ch-ua-platform"] = f'"{platform}"'
        return headers

    async def _backoff(self, attempt: int, retry_after: Optional[float] = None) -> None:
        base = float(self.settings.RETRY_BACKOFF_BASE or 0)
        cap = float(self.settings.RETRY_BACKOFF_MAX or 0)
        delay = retry_after if retry_after is not None else base * (2 ** max(0, attempt - 1))
        if cap > 0:
            delay = min(float(delay), cap)
        if delay > 0:
            await asyncio.sleep(delay * random.uniform(0.8, 1.2))

    @staticmethod
    def _retry_after_from(response: httpx.Response) -> Optional[float]:
        value = response.headers.get("retry-after")
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            return None

    # ------------------------------------------------------------------ 链接解析
    async def extract_links(self, url: str) -> List[str]:
        """从输入文本中提取小红书链接（保留兼容的异步接口）。"""
        return parse_links(url, base_url=self.settings.XHS_BASE_URL)

    async def resolve_link(
        self, url: str, cookie: Optional[str] = None, proxy: Optional[str] = None
    ) -> ResolvedLink:
        links = parse_links(url, base_url=self.settings.XHS_BASE_URL)
        if not links:
            raise InvalidLinkError(
                "未在输入中识别到小红书/RedNote 链接；支持 /explore/、/discovery/item/、"
                "/user/profile/.../作品ID、xhslink.com 短链或 24 位作品 ID"
            )
        current = links[0]
        if is_short_link(current):
            current = await self._resolve_short_link(current, cookie=cookie, proxy=proxy)
        note_id = extract_note_id(current)
        if not note_id:
            raise InvalidLinkError(
                "链接中未找到作品 ID；请使用包含 /explore/{id} 或 /discovery/item/{id} 的完整作品链接"
            )
        return ResolvedLink(url=current, note_id=note_id)

    def _extract_short_link_target(self, html: str, base_url: str) -> Optional[str]:
        for pattern in _SHORT_REDIRECT_PATTERNS:
            match = re.search(pattern, html or "", re.IGNORECASE)
            if not match:
                continue
            target = urljoin(base_url, html_lib.unescape(match.group(1).strip()))
            if is_supported_link(target) and extract_note_id(target):
                return target
        return None

    async def _resolve_short_link(
        self, short_url: str, *, cookie: Optional[str] = None, proxy: Optional[str] = None
    ) -> str:
        current = short_url
        use_cookie = cookie or self.pool.peek_cookie()
        for _ in range(6):
            try:
                response = await self._send(
                    "GET",
                    current,
                    headers=self._page_headers(),
                    cookie=use_cookie,
                    proxy=proxy,
                    follow_redirects=False,
                )
            except httpx.TimeoutException as exc:
                raise UpstreamError("解析短链接超时") from exc
            except httpx.HTTPError as exc:
                raise UpstreamError(f"解析短链接失败: {type(exc).__name__}: {exc}") from exc

            location = response.headers.get("location")
            if response.status_code in (301, 302, 303, 307, 308) and location:
                current = urljoin(current, location)
                if not is_short_link(current) and is_supported_link(current) and extract_note_id(current):
                    return current
                continue
            if response.status_code in (404, 406, 410):
                raise TokenExpiredError("短链接已失效，请在小红书 App 中重新复制分享链接")
            if response.status_code in (401, 403, 429, 461, 471):
                raise RiskControlError(
                    f"解析短链接被拒绝 (HTTP {response.status_code})，请稍后再试或更换网络/Cookie"
                )
            target = self._extract_short_link_target(response.text, current)
            if target:
                return target
            if extract_note_id(current):
                return current
            break
        raise InvalidLinkError("短链接解析失败：未能跳转到有效的作品链接，请重新复制分享链接")

    # ------------------------------------------------------------------ 数据获取
    def _not_found_error(self, url: str) -> TokenExpiredError:
        if not has_xsec_token(url):
            return TokenExpiredError(
                "链接缺少 xsec_token：小红书现已要求作品链接携带 xsec_token，"
                "请在 App/网页中 分享 → 复制链接 后重试"
            )
        return TokenExpiredError(
            "作品无法访问：xsec_token 可能已过期或不匹配，或作品已删除/设为私密；"
            "请重新复制完整分享链接（含 xsec_token）"
        )

    async def _try_browser(self, url: str, cookie: Optional[str]) -> Optional[BrowserResult]:
        if self.browser is None or not self.settings.BROWSER_FALLBACK:
            return None
        try:
            return await self.browser.fetch_state(url, cookie=cookie)
        except BrowserUnavailableError as exc:
            logger.warning(f"浏览器兜底暂不可用: {exc}")
            return None

    async def get_work_data(
        self,
        url: str,
        cookie: Optional[str] = None,
        proxy: Optional[str] = None,
    ) -> Dict[str, Any]:
        """获取单个作品数据；失败时抛出带错误码的 XHSError，不再返回假数据。"""
        explicit_cookie = normalize_cookie(cookie)
        use_pool = not explicit_cookie
        resolved = await self.resolve_link(url, cookie=explicit_cookie or None, proxy=proxy)

        pool_size = len(self.pool.list_entries())
        max_attempts = max(1 + self.max_retry, pool_size + 1)
        max_attempts = min(max_attempts, 25)

        excluded: set[str] = set()
        current_entry_id: Optional[str] = None
        session_cookie: Optional[str] = explicit_cookie or None
        last_error: Optional[XHSError] = None
        attempts = 0
        transient_failures = 0
        cookie_less_attempted = False

        while attempts < max_attempts:
            attempts += 1
            if use_pool:
                entry: Optional[CookieEntry] = self.pool.acquire(exclude=excluded)
                if entry is None:
                    # 池里完全没有 Cookie 时，允许无 Cookie 尝试一次（部分公开页面可直接访问）
                    if attempts == 1 and not cookie_less_attempted and not excluded and not pool_size:
                        cookie_less_attempted = True
                        current_entry_id = None
                        session_cookie = None
                    else:
                        break
                else:
                    current_entry_id = entry.id
                    session_cookie = entry.cookie
            else:
                current_entry_id = None
                session_cookie = explicit_cookie

            try:
                response = await self._send(
                    "GET",
                    resolved.url,
                    headers=self._page_headers(),
                    cookie=session_cookie,
                    proxy=proxy,
                    follow_redirects=True,
                )
            except httpx.TimeoutException:
                transient_failures += 1
                last_error = UpstreamError(f"请求小红书超时（{self.timeout:.0f}s）")
                await self._backoff(transient_failures)
                continue
            except httpx.HTTPError as exc:
                transient_failures += 1
                last_error = UpstreamError(f"网络请求失败: {type(exc).__name__}: {exc}")
                await self._backoff(transient_failures)
                continue

            # 把响应里的 Set-Cookie 写回当前 Cookie（会话续期 / 风控 Cookie 更新）
            set_cookies = response.headers.get_list("set-cookie")
            if session_cookie and set_cookies:
                updated_cookie = apply_set_cookie(session_cookie, set_cookies)
                if updated_cookie and updated_cookie != session_cookie:
                    session_cookie = updated_cookie
                    if use_pool and current_entry_id:
                        self.pool.update_cookie(current_entry_id, updated_cookie)

            status = response.status_code
            final_url = str(response.url)

            # ---- 状态码分类 ----
            if status == 406:
                raise self._not_found_error(resolved.url)
            if status in (461, 471):
                # 安全验证：不要连续重试，否则容易触发强制退出登录
                if use_pool and current_entry_id:
                    self.pool.record_failure(
                        current_entry_id, cooldown=self.settings.RISK_COOLDOWN, detail=f"http_{status}"
                    )
                raise RiskControlError(
                    f"触发小红书安全验证 (HTTP {status})，已停止重试并冷却当前 Cookie；"
                    f"请等待约 {self.settings.RISK_COOLDOWN} 秒后再试，或更换网络/账号",
                    retry_after=self.settings.RISK_COOLDOWN,
                )
            if status == 429:
                if use_pool and current_entry_id:
                    self.pool.record_failure(
                        current_entry_id, cooldown=self.settings.RISK_COOLDOWN, detail="http_429"
                    )
                    excluded.add(current_entry_id)
                transient_failures += 1
                last_error = RiskControlError(
                    "请求过于频繁 (HTTP 429)，请降低请求频率或稍后再试",
                    retry_after=self.settings.RISK_COOLDOWN,
                )
                await self._backoff(transient_failures, retry_after=self._retry_after_from(response))
                continue
            if status == 401:
                if use_pool and current_entry_id:
                    self.pool.record_failure(current_entry_id, permanent=True, detail="http_401")
                    excluded.add(current_entry_id)
                last_error = LoginRequiredError("Cookie 未登录或已失效 (HTTP 401)")
                if not use_pool:
                    break
                continue
            if status == 403:
                if use_pool and current_entry_id:
                    self.pool.record_failure(
                        current_entry_id, cooldown=self.settings.COOKIE_COOLDOWN, detail="http_403"
                    )
                    excluded.add(current_entry_id)
                last_error = RiskControlError(
                    f"小红书返回 HTTP 403（Cookie 可能失效或触发风控），已冷却当前 Cookie",
                    retry_after=self.settings.COOKIE_COOLDOWN,
                )
                if not use_pool:
                    break
                continue
            if status == 404:
                raise NoteNotFoundError("作品不存在或已被删除 (HTTP 404)")
            if status >= 500:
                transient_failures += 1
                last_error = UpstreamError(f"小红书服务异常 (HTTP {status})")
                await self._backoff(transient_failures, retry_after=self._retry_after_from(response))
                continue
            if status != 200:
                raise UpstreamError(f"小红书返回了未预期的状态码: HTTP {status}")

            # ---- 200 响应解析 ----
            state = extract_initial_state(response.text)
            note = find_note(state, resolved.note_id) if state else None
            if note:
                if use_pool and current_entry_id:
                    self.pool.record_success(current_entry_id)
                work = build_work_data(note, page_url=final_url, note_id=resolved.note_id)
                logger.info(
                    f"✅ 获取作品成功: {work.get('作品ID')} | {work.get('作品标题', '')[:30]} | "
                    f"{work.get('作品类型')} | 下载地址 {len(work.get('下载地址') or [])} 个"
                )
                return work

            if is_login_url(final_url):
                if use_pool and current_entry_id:
                    self.pool.record_failure(current_entry_id, permanent=True, detail="login_redirect")
                    excluded.add(current_entry_id)
                last_error = LoginRequiredError("Cookie 未登录或已失效（请求被重定向到登录页）")
                if not use_pool:
                    break
                continue

            if is_not_found_url(final_url):
                raise self._not_found_error(resolved.url)

            if state is not None and logged_in_from_state(state) is False:
                if use_pool and current_entry_id:
                    self.pool.record_failure(current_entry_id, permanent=True, detail="not_logged_in")
                    excluded.add(current_entry_id)
                last_error = LoginRequiredError("当前 Cookie 未登录或已失效（页面显示未登录且无作品数据）")
                if not use_pool:
                    break
                continue

            # ---- 浏览器兜底 ----
            browser_result = await self._try_browser(final_url, session_cookie)
            if browser_result is not None:
                browser_state = browser_result.state
                browser_note = find_note(browser_state, resolved.note_id) if browser_state else None
                browser_logged_in = logged_in_from_state(browser_state) if browser_state else None
                if browser_result.cookies and (browser_note or browser_logged_in is True):
                    try:
                        browser_entry, _ = self.pool.upsert(browser_result.cookies, source="browser")
                        session_cookie = browser_entry.cookie
                        if use_pool:
                            current_entry_id = browser_entry.id
                    except ValueError:
                        pass
                if browser_note:
                    if use_pool and current_entry_id:
                        self.pool.record_success(current_entry_id)
                    work = build_work_data(
                        browser_note,
                        page_url=browser_result.final_url or final_url,
                        note_id=resolved.note_id,
                    )
                    logger.info(f"✅ 浏览器兜底解析成功: {work.get('作品ID')}")
                    return work
                browser_final = browser_result.final_url or final_url
                if is_not_found_url(browser_final):
                    raise self._not_found_error(resolved.url)
                if is_login_url(browser_final) or browser_logged_in is False:
                    if use_pool and current_entry_id:
                        self.pool.record_failure(
                            current_entry_id, permanent=True, detail="browser_login_required"
                        )
                        excluded.add(current_entry_id)
                    last_error = LoginRequiredError("当前 Cookie 未登录或已失效（浏览器中同样被要求登录）")
                    if not use_pool:
                        break
                    continue

            # ---- HTTP 已返回但未解析到数据 ----
            if use_pool and current_entry_id:
                self.pool.record_failure(
                    current_entry_id, cooldown=self.settings.COOKIE_COOLDOWN, detail="parse_no_note"
                )
                excluded.add(current_entry_id)
            last_error = ParseError(
                "页面已返回但未能解析出作品数据（可能触发了验证码、页面改版或当前网络区域受限）"
            )
            if not use_pool:
                break

        if last_error is not None:
            if isinstance(last_error, LoginRequiredError) and use_pool:
                raise LoginRequiredError(
                    "Cookie 池中没有可用的登录状态：所有 Cookie 均未登录或已失效。"
                    "请更新 COOKIE，或运行 python scripts/browser_login.py 重新登录以刷新 Cookie"
                )
            raise last_error
        raise LoginRequiredError(
            "Cookie 池中没有可用 Cookie：请配置 COOKIE，或运行 python scripts/browser_login.py "
            "登录后自动写入 Cookie 池"
        )

    # ------------------------------------------------------------------ Cookie 校验与维护
    async def validate_cookie_string(
        self, cookie: Optional[str], proxy: Optional[str] = None
    ) -> Tuple[bool, str]:
        """探测 Cookie 登录状态；返回 (是否已登录, 原因)。"""
        try:
            response = await self._send(
                "GET",
                self.settings.home_url,
                headers=self._page_headers(),
                cookie=cookie,
                proxy=proxy,
                follow_redirects=True,
            )
        except httpx.TimeoutException:
            return False, "network_timeout"
        except httpx.HTTPError as exc:
            return False, f"network_{type(exc).__name__}"

        status = response.status_code
        if status in (401, 403):
            return False, f"http_{status}"
        if status in (429, 461, 471):
            return False, f"rate_limited_{status}"
        if status >= 500 or status != 200:
            return False, f"http_{status}"

        final_url = str(response.url)
        if is_login_url(final_url):
            return False, "login_redirect"
        state = extract_initial_state(response.text)
        if state is not None:
            logged_in = logged_in_from_state(state)
            if logged_in is True:
                return True, "logged_in"
            if logged_in is False:
                return False, "not_logged_in"
        return False, "unverified"

    async def add_cookie(
        self, cookie: str, *, source: str = "api", validate: bool = True, proxy: Optional[str] = None
    ) -> Dict[str, Any]:
        cleaned = normalize_cookie(cookie)
        if not cleaned:
            raise ValueError("Cookie 为空或格式不正确（应形如 name=value; name2=value2）")
        entry, created = self.pool.upsert(cleaned, source=source)
        detail = "not_validated"
        valid = False
        if validate:
            valid, detail = await self.validate_cookie_string(entry.cookie, proxy=proxy)
            self.pool.record_validation(entry.id, valid, detail)
        info = self.pool.info_for(entry.id) or self.pool._entry_info(entry)
        info = dict(info)
        info["created"] = created
        info["validation"] = detail
        info["valid"] = valid
        return info

    async def run_maintenance(self, *, browser_refresh: bool = True) -> Dict[str, Any]:
        """校验 Cookie 池中的全部 Cookie，并可选地从浏览器配置刷新 Cookie。"""
        self.pool.reload_if_changed()
        report: Dict[str, Any] = {
            "checked": 0,
            "valid": 0,
            "not_valid": 0,
            "browser_refresh": "disabled",
            "timestamp": datetime.now().isoformat(),
        }
        for entry in self.pool.list_entries():
            ok, detail = await self.validate_cookie_string(entry.cookie)
            self.pool.record_validation(entry.id, ok, detail)
            report["checked"] += 1
            if ok:
                report["valid"] += 1
                logger.info(f"Cookie 校验通过: {entry.id} ({detail})")
            else:
                report["not_valid"] += 1
                logger.warning(f"Cookie 校验未通过: {entry.id} ({detail})")
            await asyncio.sleep(random.uniform(0.3, 0.9))

        if (
            browser_refresh
            and self.browser is not None
            and self.settings.BROWSER_AUTO_REFRESH
        ):
            try:
                result = await self.browser.refresh_from_profile()
            except BrowserProfileNotReady as exc:
                report["browser_refresh"] = f"profile_not_ready: {exc}"
            except BrowserUnavailableError as exc:
                report["browser_refresh"] = f"unavailable: {exc}"
            except Exception as exc:  # noqa: BLE001
                report["browser_refresh"] = f"error: {type(exc).__name__}: {str(exc)[:200]}"
            else:
                if result.logged_in is True and result.cookies:
                    try:
                        entry, created = self.pool.upsert(result.cookies, source="browser")
                        self.pool.record_success(entry.id)
                        report["browser_refresh"] = "refreshed" if created else "updated"
                        logger.info(
                            f"已从浏览器配置刷新 Cookie: {entry.id} ({'新增' if created else '更新'})"
                        )
                    except ValueError as exc:
                        report["browser_refresh"] = f"error: {exc}"
                else:
                    report["browser_refresh"] = "not_logged_in"
                    logger.warning(
                        "浏览器配置当前不是登录状态（Cookie 可能已过期），"
                        "请运行 python scripts/browser_login.py 重新登录"
                    )

        report["counts"] = self.pool.counts()
        return report

    # ------------------------------------------------------------------ 下载
    @staticmethod
    def _select_download_urls(work: Dict[str, Any], index: Optional[List[Any]]) -> List[str]:
        if work.get("作品类型") == "视频":
            return list(work.get("下载地址") or [])[:1]
        images = list(work.get("图片地址") or work.get("下载地址") or [])
        if not images:
            return []
        if not index:
            return images
        selected: List[str] = []
        for item in index:
            text = str(item).strip()
            if re.fullmatch(r"\d+", text):
                position = int(text)
                if 1 <= position <= len(images):
                    selected.append(images[position - 1])
                continue
            match = re.fullmatch(r"(\d+)\s*[-~]\s*(\d+)", text)
            if match:
                start, end = int(match.group(1)), int(match.group(2))
                if start > end:
                    start, end = end, start
                for position in range(max(1, start), min(len(images), end) + 1):
                    selected.append(images[position - 1])
        return _dedupe(selected)

    @staticmethod
    def _default_extension(url: str, work_type: str) -> str:
        match = _URL_EXT_RE.search(urlparse(url).path)
        if match:
            ext = match.group(1).lower()
            return ".jpg" if ext == "jpeg" else f".{ext}"
        return ".mp4" if work_type == "视频" else ".jpg"

    async def _download_file(
        self,
        url: str,
        dest_dir: Path,
        stem: str,
        default_ext: str,
        headers: Dict[str, str],
        proxy: Optional[str],
        skip: bool,
    ) -> Optional[Path]:
        if skip and (dest_dir / f"{stem}{default_ext}").exists():
            existing = dest_dir / f"{stem}{default_ext}"
            if existing.stat().st_size > 0:
                return existing

        client = self._get_client(proxy)
        retries = max(0, int(self.settings.DOWNLOAD_RETRY))
        for attempt in range(retries + 1):
            tmp_path: Optional[Path] = None
            try:
                async with client.stream(
                    "GET",
                    url,
                    headers=headers,
                    timeout=httpx.Timeout(float(self.settings.DOWNLOAD_TIMEOUT), connect=15.0),
                    follow_redirects=True,
                ) as response:
                    if response.status_code != 200:
                        raise UpstreamError(f"下载返回 HTTP {response.status_code}")
                    content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                    ext = _EXT_BY_CONTENT_TYPE.get(content_type, default_ext)
                    dest = dest_dir / f"{stem}{ext}"
                    if skip and dest.exists() and dest.stat().st_size > 0:
                        return dest
                    tmp_path = dest.with_name(dest.name + ".part")
                    if aiofiles is not None:
                        async with aiofiles.open(tmp_path, "wb") as handle:
                            async for chunk in response.aiter_bytes(int(self.settings.CHUNK_SIZE)):
                                await handle.write(chunk)
                    else:  # pragma: no cover
                        with open(tmp_path, "wb") as handle:
                            async for chunk in response.aiter_bytes(int(self.settings.CHUNK_SIZE)):
                                handle.write(chunk)
                os.replace(tmp_path, dest)
                return dest
            except Exception as exc:  # noqa: BLE001
                if tmp_path is not None:
                    with suppress(OSError):
                        tmp_path.unlink()
                if attempt < retries:
                    await self._backoff(attempt + 1)
                    continue
                logger.error(f"下载失败: {url[:100]} | {type(exc).__name__}: {exc}")
                return None
        return None

    async def download_work(
        self,
        urls: List[str],
        work_title: str,
        author: str,
        work_type: str,
        *,
        work_id: str = "",
        proxy: Optional[str] = None,
        referer: Optional[str] = None,
        skip: bool = False,
    ) -> List[str]:
        """下载作品文件；返回成功保存的文件路径列表（单个文件失败不会中断其他文件）。"""
        if not urls:
            return []
        safe_author = sanitize_filename(author or "unknown", 40)
        safe_title = sanitize_filename(work_title or work_id or "untitled", 60)
        folder_name = f"{safe_title}_{work_id}" if work_id else safe_title
        download_dir = Path(self.settings.WORK_PATH) / self.settings.FOLDER_NAME / safe_author / folder_name
        try:
            download_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.error(f"创建下载目录失败: {download_dir} | {exc}")
            return []

        headers = {
            "User-Agent": self.settings.USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer or (self.settings.XHS_BASE_URL.rstrip("/") + "/"),
        }
        saved: List[str] = []
        logger.info(f"开始下载: {work_title} ({work_type})，共 {len(urls)} 个文件 -> {download_dir}")
        for idx, url in enumerate(urls, 1):
            stem = f"{safe_title}_{idx:02d}"
            path = await self._download_file(
                url,
                download_dir,
                stem,
                self._default_extension(url, work_type),
                headers,
                proxy,
                skip,
            )
            if path is not None:
                saved.append(str(path))
                logger.info(f"✅ 下载成功 ({idx}/{len(urls)}): {path}")
        logger.info(f"下载完成: {len(saved)}/{len(urls)} 个文件")
        return saved

    # ------------------------------------------------------------------ 完整流程
    async def extract(
        self,
        url: str,
        download: bool = False,
        index: Optional[List[Any]] = None,
        cookie: Optional[str] = None,
        proxy: Optional[str] = None,
        skip: bool = False,
    ) -> List[Dict[str, Any]]:
        """提取作品数据；download=True 时同步下载到本地目录。异常向上抛出，由 API 层统一处理。"""
        work = await self.get_work_data(url, cookie=cookie, proxy=proxy)
        if download:
            urls_to_download = self._select_download_urls(work, index)
            saved: List[str] = []
            if urls_to_download:
                saved = await self.download_work(
                    urls_to_download,
                    work.get("作品标题") or work.get("作品ID") or "untitled",
                    work.get("作者昵称") or "unknown",
                    work.get("作品类型") or "图文",
                    work_id=str(work.get("作品ID") or ""),
                    proxy=proxy,
                    referer=work.get("作品链接") or None,
                    skip=skip,
                )
            work["下载文件"] = saved
            if not urls_to_download:
                work["下载状态"] = "没有可下载的文件"
            else:
                work["下载状态"] = "成功" if len(saved) >= len(urls_to_download) else (
                    "部分成功" if saved else "下载失败，详见服务日志"
                )
        return [work]
