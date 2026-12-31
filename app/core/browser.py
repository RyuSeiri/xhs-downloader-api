"""可选的 Playwright 浏览器能力：

1. 普通 HTTP 请求拿不到作品数据（验证码/登录弹窗/纯前端渲染）时，用真实浏览器兜底获取。
2. 定时从持久化浏览器配置（由 scripts/browser_login.py 登录生成）中导出最新 Cookie，
   让 Cookie 池可以自动刷新，而不是依赖一份手工复制、迟早过期的 Cookie。

Playwright 属于可选依赖：未安装时相关功能会抛出 BrowserUnavailableError 并按不可用处理，
不会影响服务主流程。
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import unquote, urlparse

from app.core.cookie_store import parse_cookie_string, serialize_cookie_string
from app.core.parsing import find_note, is_login_url, is_not_found_url, logged_in_from_state

_COOKIE_ROOTS = ("xiaohongshu.com", "rednote.com")


class BrowserError(Exception):
    pass


class BrowserUnavailableError(BrowserError):
    """Playwright 未安装、浏览器未安装或启动失败。"""


class BrowserProfileNotReady(BrowserError):
    """尚未通过 scripts/browser_login.py 生成登录配置。"""


@dataclass
class BrowserResult:
    state: Optional[Dict[str, Any]]
    final_url: str
    cookies: str
    logged_in: Optional[bool]


def proxy_config(proxy: Optional[str]) -> Optional[Dict[str, str]]:
    """把代理 URL 转成 Playwright 的 proxy 配置。"""
    if not proxy:
        return None
    raw = proxy.strip()
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    if not parsed.hostname:
        return None
    server = f"{parsed.scheme or 'http'}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    config: Dict[str, str] = {"server": server}
    if parsed.username:
        config["username"] = unquote(parsed.username)
    if parsed.password:
        config["password"] = unquote(parsed.password)
    return config


def serialize_browser_cookies(cookies: Iterable[Dict[str, Any]], url: Optional[str] = None) -> str:
    """把 Playwright context.cookies() 的结果转成 Cookie 请求头字符串。"""
    host = ""
    if url:
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            host = ""
    roots = [root for root in _COOKIE_ROOTS if host == root or host.endswith("." + root)] if host else []
    mapping: Dict[str, str] = {}
    for cookie in cookies or []:
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        allowed = False
        for root in (roots or list(_COOKIE_ROOTS)):
            if domain == root or domain.endswith("." + root):
                allowed = True
                break
        if not allowed:
            continue
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        if name:
            mapping.pop(name, None)
            mapping[name] = value
    return serialize_cookie_string(mapping)


def _is_missing_browser_error(message: str) -> bool:
    lowered = message.lower()
    return "executable doesn't exist" in lowered or "playwright install" in lowered


class BrowserManager:
    """管理无头浏览器（兜底抓取）和持久化配置（Cookie 刷新）。"""

    def __init__(
        self,
        *,
        profile_dir: Path | str,
        proxy: Optional[str] = None,
        headless: bool = True,
        timeout: int = 30,
        user_agent: str = "",
        home_url: str = "",
        logger: Any = None,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.proxy = proxy
        self.headless = headless
        self.timeout = max(5, int(timeout))
        self.user_agent = user_agent
        self.home_url = home_url
        self._logger = logger
        self._lock = asyncio.Lock()
        self._playwright: Any = None
        self._browser: Any = None
        self._fatal_reason: Optional[str] = None

    @property
    def profile_ready(self) -> bool:
        try:
            return self.profile_dir.exists() and any(self.profile_dir.iterdir())
        except OSError:
            return False

    def _log(self, level: str, message: str) -> None:
        if self._logger is not None:
            getattr(self._logger, level, self._logger.info)(message)

    async def _ensure_browser_locked(self) -> Any:
        if self._browser is not None and getattr(self._browser, "is_connected", lambda: True)():
            return self._browser
        if self._fatal_reason:
            raise BrowserUnavailableError(self._fatal_reason)
        try:
            from playwright.async_api import async_playwright
        except Exception as exc:  # ImportError 等
            self._fatal_reason = (
                "未安装 playwright，请执行: pip install playwright && python -m playwright install chromium"
            )
            raise BrowserUnavailableError(self._fatal_reason) from exc

        if self._playwright is None:
            try:
                self._playwright = await async_playwright().start()
            except Exception as exc:
                raise BrowserUnavailableError(f"Playwright 初始化失败: {exc}") from exc

        try:
            self._browser = await self._playwright.chromium.launch(
                headless=self.headless,
                proxy=proxy_config(self.proxy),
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as exc:
            message = str(exc)
            if _is_missing_browser_error(message):
                self._fatal_reason = "Playwright 浏览器未安装，请执行: python -m playwright install chromium"
                raise BrowserUnavailableError(self._fatal_reason) from exc
            raise BrowserUnavailableError(f"启动浏览器失败: {message[:200]}") from exc
        return self._browser

    async def fetch_state(self, url: str, cookie: Optional[str] = None) -> BrowserResult:
        """用无头浏览器打开作品页并返回页面状态与最新 Cookie。"""
        async with self._lock:
            browser = await self._ensure_browser_locked()
            context = None
            try:
                context = await browser.new_context(
                    user_agent=self.user_agent or None,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    viewport={"width": 1440, "height": 900},
                )
                if cookie:
                    mapping = parse_cookie_string(cookie)
                    if mapping:
                        cookies: List[Dict[str, str]] = []
                        for name, value in mapping.items():
                            for domain in (".xiaohongshu.com", ".rednote.com"):
                                cookies.append({"name": name, "value": value, "domain": domain, "path": "/"})
                        try:
                            await context.add_cookies(cookies)
                        except Exception:
                            pass

                page = await context.new_page()
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
                except Exception:
                    # 资源未加载完也可能已经渲染出状态，继续尝试读取
                    pass

                state: Optional[Dict[str, Any]] = None
                final_url = page.url or url
                loop = asyncio.get_running_loop()
                deadline = loop.time() + max(3.0, min(float(self.timeout), 15.0))
                while True:
                    try:
                        raw = await page.evaluate(
                            "() => { try { return JSON.stringify(window.__INITIAL_STATE__ || null); } "
                            "catch (e) { return null; } }"
                        )
                        state = json.loads(raw) if raw and raw not in ("null", "undefined") else None
                    except Exception:
                        state = None
                    try:
                        final_url = page.url or final_url
                    except Exception:
                        pass
                    if state and find_note(state):
                        break
                    if is_not_found_url(final_url) or is_login_url(final_url):
                        break
                    if loop.time() >= deadline:
                        break
                    try:
                        if page.is_closed():
                            break
                    except Exception:
                        break
                    await asyncio.sleep(0.6)

                raw_cookies = await context.cookies()
                return BrowserResult(
                    state=state,
                    final_url=final_url,
                    cookies=serialize_browser_cookies(raw_cookies, final_url),
                    logged_in=logged_in_from_state(state),
                )
            except BrowserUnavailableError:
                raise
            except Exception as exc:
                raise BrowserUnavailableError(
                    f"浏览器获取页面失败: {type(exc).__name__}: {str(exc)[:200]}"
                ) from exc
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass

    async def refresh_from_profile(self) -> BrowserResult:
        """从登录脚本生成的持久化浏览器配置中读取当前登录状态与 Cookie。"""
        async with self._lock:
            if not self.profile_ready:
                raise BrowserProfileNotReady(
                    f"浏览器配置不存在或为空: {self.profile_dir}")
            if self._fatal_reason:
                raise BrowserUnavailableError(self._fatal_reason)
            try:
                from playwright.async_api import async_playwright
            except Exception as exc:
                self._fatal_reason = (
                    "未安装 playwright，请执行: pip install playwright && python -m playwright install chromium"
                )
                raise BrowserUnavailableError(self._fatal_reason) from exc

            playwright = None
            context = None
            try:
                playwright = await async_playwright().start()
                launch_kwargs: Dict[str, Any] = {
                    "user_data_dir": str(self.profile_dir),
                    "headless": self.headless,
                    "locale": "zh-CN",
                    "timezone_id": "Asia/Shanghai",
                    "viewport": {"width": 1440, "height": 900},
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if self.user_agent:
                    launch_kwargs["user_agent"] = self.user_agent
                proxy = proxy_config(self.proxy)
                if proxy:
                    launch_kwargs["proxy"] = proxy
                try:
                    context = await playwright.chromium.launch_persistent_context(**launch_kwargs)
                except Exception as exc:
                    message = str(exc)
                    if _is_missing_browser_error(message):
                        self._fatal_reason = "Playwright 浏览器未安装，请执行: python -m playwright install chromium"
                        raise BrowserUnavailableError(self._fatal_reason) from exc
                    raise BrowserUnavailableError(f"启动浏览器配置失败: {message[:200]}") from exc

                pages = context.pages
                page = pages[0] if pages else await context.new_page()
                try:
                    await page.goto(self.home_url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
                except Exception:
                    pass

                state: Optional[Dict[str, Any]] = None
                loop = asyncio.get_running_loop()
                deadline = loop.time() + max(3.0, min(float(self.timeout), 15.0))
                while True:
                    try:
                        raw = await page.evaluate(
                            "() => { try { return JSON.stringify(window.__INITIAL_STATE__ || null); } "
                            "catch (e) { return null; } }"
                        )
                        state = json.loads(raw) if raw and raw not in ("null", "undefined") else None
                    except Exception:
                        state = None
                    if logged_in_from_state(state) is True:
                        break
                    if loop.time() >= deadline:
                        break
                    await asyncio.sleep(0.8)

                final_url = page.url or self.home_url
                raw_cookies = await context.cookies()
                logged_in = logged_in_from_state(state)
                if is_login_url(final_url):
                    logged_in = False
                return BrowserResult(
                    state=state,
                    final_url=final_url,
                    cookies=serialize_browser_cookies(raw_cookies),
                    logged_in=logged_in,
                )
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                if playwright is not None:
                    try:
                        await playwright.stop()
                    except Exception:
                        pass

    async def close(self) -> None:
        async with self._lock:
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright is not None:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
