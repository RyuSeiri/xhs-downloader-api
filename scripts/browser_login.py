"""交互式浏览器登录脚本：生成/刷新供 API 使用的 Cookie。

用法：
    pip install playwright
    python -m playwright install chromium
    python scripts/browser_login.py

脚本会打开一个可见的 Chromium（使用持久化用户目录 data/browser_profile），
你在浏览器中完成小红书/RedNote 登录后，脚本会把登录 Cookie 写入 data/cookies.json。
之后：
- 正在运行的 API 服务会自动检测文件变化并加载新 Cookie；
- 服务每次后台检查时，会尝试从这个浏览器配置里刷新 Cookie（延长有效期）。
当平台要求重新登录时，重新运行本脚本即可。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.browser import proxy_config, serialize_browser_cookies  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.cookie_store import CookieManager, parse_cookie_string  # noqa: E402


async def _pages_logged_in(pages: List[Any]) -> bool:
    """通过页面状态 state.user.loggedIn 判断是否已登录。"""
    for page in pages:
        try:
            raw = await page.evaluate(
                "() => { try { const s = window.__INITIAL_STATE__; "
                "return JSON.stringify(s && s.user ? s.user : null); } catch (e) { return null; } }"
            )
        except Exception:
            continue
        if not raw or raw in ("null", "undefined"):
            continue
        try:
            user = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(user, dict) and user.get("loggedIn") is True:
            return True
    return False


async def _has_login_cookie(context: Any, pages: List[Any]) -> bool:
    """兜底判断：拿到 web_session 且当前页面不是登录页。"""
    try:
        cookies = await context.cookies()
    except Exception:
        return False
    if not any(c.get("name") == "web_session" and c.get("value") for c in cookies):
        return False
    for page in pages:
        try:
            url = page.url or ""
        except Exception:
            continue
        if url.startswith("http") and "/login" not in url.split("?")[0]:
            return True
    return False


def _pick_page_url(pages: List[Any]) -> str:
    """优先选一个已登录的非登录页 URL，用于只导出对应域名下的 Cookie。"""
    fallback = ""
    for page in pages:
        try:
            url = page.url or ""
        except Exception:  # noqa: BLE001
            continue
        if not url.startswith("http"):
            continue
        if not fallback:
            fallback = url
        if "/login" not in url.split("?")[0]:
            return url
    return fallback


def _save_cookie(cookie_str: str) -> bool:
    mapping = parse_cookie_string(cookie_str)
    if not mapping.get("web_session"):
        print("尚未获取到 web_session，继续等待登录完成...")
        return False
    manager = CookieManager(
        settings.cookie_store_path,
        cooldown_seconds=settings.COOKIE_COOLDOWN,
        risk_cooldown_seconds=settings.RISK_COOLDOWN,
    )
    entry, created = manager.upsert(cookie_str, source="browser-login")
    manager.record_success(entry.id)
    print(
        f"✅ 登录成功，Cookie 已保存到 {settings.cookie_store_path}"
        f"（共 {len(mapping)} 项，{'新增' if created else '更新'}）"
    )
    print("正在运行的 API 服务会自动检测并加载新 Cookie；也可调用 POST /api/v1/cookies/refresh 立即校验。")
    return True


async def main() -> int:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("未安装 playwright，请先执行：")
        print("  pip install playwright")
        print("  python -m playwright install chromium")
        return 1

    profile_dir = settings.browser_profile_path
    profile_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 68)
    print("小红书 / RedNote 浏览器登录（用于生成供 API 使用的持久 Cookie）")
    print(f"浏览器配置目录: {profile_dir}")
    print("提示：如果 API 服务正在运行，建议先停止再运行本脚本，避免浏览器配置目录被占用。")
    print("=" * 68)

    async with async_playwright() as playwright:
        launch_kwargs = {
            "user_data_dir": str(profile_dir),
            "headless": False,
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "viewport": {"width": 1440, "height": 900},
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        proxy = proxy_config(settings.PROXY)
        if proxy:
            launch_kwargs["proxy"] = proxy
        try:
            context = await playwright.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            print(f"启动浏览器失败: {exc}")
            print("请确认已执行: python -m playwright install chromium")
            return 1

        pages = context.pages
        page = pages[0] if pages else await context.new_page()
        try:
            await page.goto(settings.home_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:  # noqa: BLE001
            print(f"打开首页失败（可手动在浏览器地址栏打开小红书）: {exc}")

        print("请在弹出的浏览器中完成登录（扫码或手机号验证码）。")
        print("登录成功后脚本会自动保存 Cookie；按 Ctrl+C 可提前退出。\n")

        deadline = time.monotonic() + 600
        saved = False
        last_tip = time.monotonic()
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(2)
                pages = list(context.pages)
                if not pages:
                    print("\n浏览器窗口已关闭，退出。")
                    break
                logged_in = await _pages_logged_in(pages) or await _has_login_cookie(context, pages)
                if logged_in:
                    await asyncio.sleep(2)  # 等待站点把完整 Cookie 写入
                    cookies = await context.cookies()
                    cookie_str = serialize_browser_cookies(cookies, _pick_page_url(pages) or None)
                    if _save_cookie(cookie_str):
                        saved = True
                        break
                elif time.monotonic() - last_tip > 15:
                    print("等待登录中... 请在弹出的浏览器中完成登录。")
                    last_tip = time.monotonic()
        except KeyboardInterrupt:
            print("\n收到中断，尝试保存当前登录状态...")
            try:
                cookies = await context.cookies()
                saved = _save_cookie(serialize_browser_cookies(cookies, _pick_page_url(list(context.pages)) or None))
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                await context.close()
            except Exception:  # noqa: BLE001
                pass

    if not saved:
        print("未检测到登录状态，未保存 Cookie。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
