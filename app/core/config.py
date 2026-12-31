"""配置管理模块"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _none_if_blank(value: Any) -> Optional[str]:
    """把空字符串以及 .env 中常见的 null/none 字面量统一成 None。"""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.lower() in {"null", "none", "nil"}:
            return None
        return value
    return value


class Settings(BaseSettings):
    """应用配置"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # ---------- 应用基础信息 ----------
    API_TITLE: str = "小红书下载 API 服务"
    API_VERSION: str = "2.0.0"
    API_DESCRIPTION: str = """
    小红书(Xiaohongshu/RedNote)作品解析与下载 API 服务

    支持功能:
    - 获取作品数据、下载地址
    - 下载作品文件(视频/图文/动图)
    - 多 Cookie 池轮换、失败冷却、过期自动检测
    - 可选 Playwright 浏览器兜底与 Cookie 自动刷新
    """

    # ---------- 服务器配置 ----------
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 5556
    API_LOG_LEVEL: str = "info"
    API_DEBUG: bool = False
    API_RELOAD: bool = False
    # 保护 /cookies 写入类接口；留空时仅允许本机访问
    ADMIN_API_KEY: Optional[str] = None

    # ---------- 下载配置 ----------
    DOWNLOAD_DIR: str = "./downloads"
    WORK_PATH: str = "./"
    FOLDER_NAME: str = "Download"
    CHUNK_SIZE: int = 10 * 1024 * 1024  # 10MB
    DOWNLOAD_TIMEOUT: int = 120
    DOWNLOAD_RETRY: int = 2

    # ---------- 上游请求配置 ----------
    TIMEOUT: int = 15
    # 单次请求最多尝试次数 = 1 + MAX_RETRY（同时保证足够轮换 Cookie 池）
    MAX_RETRY: int = 4
    # 相邻上游请求的最小间隔（秒），0 表示不限速；批量任务请勿设为 0
    REQUEST_INTERVAL: float = 1.5
    # 同时进行的上游请求数量上限
    MAX_CONCURRENCY: int = 2
    RETRY_BACKOFF_BASE: float = 1.0
    RETRY_BACKOFF_MAX: float = 20.0
    # 触发风控（403/429/461）后 Cookie 的冷却时间（秒）
    RISK_COOLDOWN: int = 1800
    # 普通失败（解析失败等）后 Cookie 的冷却时间（秒）
    COOKIE_COOLDOWN: int = 300
    BATCH_MAX_ITEMS: int = 20

    # ---------- 代理与 Cookie ----------
    PROXY: Optional[str] = None
    # 支持单个 Cookie，或多个 Cookie（用换行或 || 分隔）
    COOKIE: Optional[str] = None

    # ---------- 上游站点 ----------
    XHS_BASE_URL: str = "https://www.xiaohongshu.com"
    # 校验 Cookie 登录状态、浏览器刷新时访问的首页；留空则使用 {XHS_BASE_URL}/explore
    XHS_HOME_URL: Optional[str] = None
    USER_AGENT: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # ---------- Cookie 池持久化与后台维护 ----------
    STATE_DIR: str = "./data"
    COOKIE_STORE_FILE: Optional[str] = None  # 默认 {STATE_DIR}/cookies.json
    # 后台校验 Cookie 的间隔（秒）；0 表示关闭后台任务
    COOKIE_CHECK_INTERVAL: int = 1800
    # 服务启动后首次执行后台检查的延迟（秒）
    COOKIE_CHECK_DELAY: int = 5

    # ---------- Playwright 浏览器兜底 / Cookie 自动刷新 ----------
    BROWSER_ENABLED: bool = True
    BROWSER_HEADLESS: bool = True
    BROWSER_FALLBACK: bool = True
    BROWSER_AUTO_REFRESH: bool = True
    BROWSER_PROFILE_DIR: Optional[str] = None  # 默认 {STATE_DIR}/browser_profile
    BROWSER_TIMEOUT: int = 30

    # ---------- 日志配置 ----------
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "logs/xhs_api.log"

    @field_validator(
        "PROXY",
        "COOKIE",
        "ADMIN_API_KEY",
        "XHS_HOME_URL",
        "COOKIE_STORE_FILE",
        "BROWSER_PROFILE_DIR",
        mode="before",
    )
    @classmethod
    def _empty_to_none(cls, value: Any) -> Optional[str]:
        return _none_if_blank(value)

    @property
    def download_path(self) -> Path:
        """下载目录路径。"""
        path = Path(self.DOWNLOAD_DIR)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def state_path(self) -> Path:
        path = Path(self.STATE_DIR)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def cookie_store_path(self) -> Path:
        if self.COOKIE_STORE_FILE:
            path = Path(self.COOKIE_STORE_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            return path
        return self.state_path / "cookies.json"

    @property
    def browser_profile_path(self) -> Path:
        if self.BROWSER_PROFILE_DIR:
            return Path(self.BROWSER_PROFILE_DIR)
        return self.state_path / "browser_profile"

    @property
    def home_url(self) -> str:
        if self.XHS_HOME_URL:
            return self.XHS_HOME_URL
        return f"{self.XHS_BASE_URL.rstrip('/')}/explore"


# 全局配置实例
settings = Settings()
