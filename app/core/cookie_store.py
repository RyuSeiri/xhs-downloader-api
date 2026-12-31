"""Cookie 解析、Set-Cookie 合并与多 Cookie 池管理。

设计目标：
- 一个 Cookie 失效时自动切换到池中其他可用 Cookie；
- 触发风控的 Cookie 进入冷却而不是被永久丢弃；
- 浏览器 Set-Cookie 对 Cookie 的更新会写回池并持久化；
- 可被 scripts/browser_login.py 或后台维护任务跨进程更新（通过文件 mtime 检测）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_COOKIE_ATTR_NAMES = {
    "path",
    "domain",
    "expires",
    "max-age",
    "secure",
    "httponly",
    "samesite",
    "priority",
    "partitioned",
    "version",
    "comment",
}

STATUS_ACTIVE = "active"
STATUS_COOLDOWN = "cooldown"
STATUS_INVALID = "invalid"


def parse_cookie_string(cookie: Optional[str]) -> Dict[str, str]:
    """把 Cookie 请求头解析成 name -> value 字典（保留顺序，忽略属性字段）。"""
    result: Dict[str, str] = {}
    if not cookie:
        return result
    for part in re.split(r";\s*|\r?\n", cookie):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name or name.lower() in _COOKIE_ATTR_NAMES:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name in result:
            del result[name]
        result[name] = value
    return result


def serialize_cookie_string(cookies: Dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def normalize_cookie(cookie: Optional[str]) -> str:
    """清理 Cookie 字符串（去空格、换行、属性字段）；格式无效时返回空串。"""
    mapping = parse_cookie_string(cookie)
    if not mapping:
        return ""
    return serialize_cookie_string(mapping)


def split_cookie_input(raw: Optional[str]) -> List[str]:
    """把配置里的多个 Cookie 拆分：支持换行分隔或 '||' 分隔。"""
    if not raw:
        return []
    result: List[str] = []
    seen = set()
    for chunk in re.split(r"\r?\n|\|\|", raw):
        cleaned = normalize_cookie(chunk)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def cookie_fingerprint(cookie: str) -> str:
    mapping = parse_cookie_string(cookie)
    payload = "&".join(f"{k}={mapping[k]}" for k in sorted(mapping))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def session_key(cookie: str) -> str:
    """用于去重的会话标识：优先 web_session（真正的登录会话），其次 a1（设备标识）。"""
    mapping = parse_cookie_string(cookie)
    if mapping.get("web_session"):
        return "web_session:" + mapping["web_session"]
    if mapping.get("a1"):
        return "a1:" + mapping["a1"]
    return "fp:" + cookie_fingerprint(cookie)


def apply_set_cookie(cookie: str, set_cookie_headers: Iterable[str]) -> str:
    """把响应头 Set-Cookie 合并进 Cookie 字符串。

    - 普通 name=value 更新/追加
    - Max-Age<=0、Expires 已过期或空值 时删除对应 Cookie
    """
    mapping = parse_cookie_string(cookie)
    for header in set_cookie_headers or []:
        parts = header.split(";")
        if not parts:
            continue
        first = parts[0].strip()
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]

        expired = False
        for attr in parts[1:]:
            attr = attr.strip()
            if "=" not in attr:
                continue
            key, attr_value = attr.split("=", 1)
            key = key.strip().lower()
            attr_value = attr_value.strip()
            if key == "max-age":
                try:
                    if int(attr_value) <= 0:
                        expired = True
                except ValueError:
                    pass
            elif key == "expires":
                try:
                    expires_at = parsedate_to_datetime(attr_value)
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)
                    if expires_at <= datetime.now(timezone.utc):
                        expired = True
                except (TypeError, ValueError, IndexError):
                    pass

        if expired or not value:
            mapping.pop(name, None)
        else:
            mapping[name] = value
    return serialize_cookie_string(mapping)


@dataclass
class CookieEntry:
    id: str
    cookie: str
    source: str = "api"
    status: str = STATUS_ACTIVE
    fail_count: int = 0
    added_at: float = field(default_factory=time.time)
    last_used: Optional[float] = None
    last_ok: Optional[float] = None
    last_fail: Optional[float] = None
    cooldown_until: Optional[float] = None
    last_error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CookieEntry":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        payload = {k: v for k, v in data.items() if k in known}
        entry = cls(**payload)
        entry.cookie = normalize_cookie(entry.cookie)
        if entry.status not in (STATUS_ACTIVE, STATUS_COOLDOWN, STATUS_INVALID):
            entry.status = STATUS_ACTIVE
        return entry


class CookieManager:
    """线程安全的多 Cookie 池。"""

    def __init__(
        self,
        store_path: Path | str,
        env_cookies: Optional[Iterable[str]] = None,
        *,
        cooldown_seconds: int = 300,
        risk_cooldown_seconds: int = 1800,
        logger: Any = None,
    ) -> None:
        self.store_path = Path(store_path)
        self._lock = threading.RLock()
        self._entries: Dict[str, CookieEntry] = {}
        self._sig: Optional[Tuple[int, int]] = None
        self._cooldown = max(0, int(cooldown_seconds))
        self._risk_cooldown = max(0, int(risk_cooldown_seconds))
        self._logger = logger
        self._load_from_disk()
        changed = False
        for raw in env_cookies or []:
            for one in split_cookie_input(raw):
                # 不因重启而重新激活 .env 中未变化、已被判定失效的旧 Cookie
                _, _, did_change = self._upsert_locked(one, "env", activate=False)
                changed = changed or did_change
        if changed:
            self._save_locked()

    # ------------------------------------------------------------------ 持久化
    def _file_sig(self) -> Optional[Tuple[int, int]]:
        try:
            stat = self.store_path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _load_from_disk(self) -> None:
        with self._lock:
            entries: Dict[str, CookieEntry] = {}
            sig = self._file_sig()
            if sig is not None:
                try:
                    raw = json.loads(self.store_path.read_text(encoding="utf-8"))
                    for item in raw.get("cookies", []) if isinstance(raw, dict) else []:
                        if not isinstance(item, dict):
                            continue
                        entry = CookieEntry.from_dict(item)
                        if not entry.id or not entry.cookie:
                            continue
                        entries[entry.id] = entry
                except (OSError, ValueError, TypeError) as exc:
                    if self._logger:
                        self._logger.warning(f"读取 Cookie 存储文件失败，将忽略: {exc}")
            self._entries = entries
            self._sig = sig

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "cookies": [entry.to_dict() for entry in self._entries.values()],
        }
        try:
            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.store_path.with_name(
                f".{self.store_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.store_path)
        except OSError as exc:
            if self._logger:
                self._logger.warning(f"写入 Cookie 存储文件失败: {exc}")
        self._sig = self._file_sig()

    def reload_if_changed(self) -> bool:
        """检测到其他进程（如登录脚本）更新了存储文件时重新加载。"""
        with self._lock:
            sig = self._file_sig()
            if sig == self._sig:
                return False
            if sig is None:
                return False
            self._load_from_disk()
            if self._logger:
                self._logger.info("检测到 Cookie 存储文件更新，已重新加载 Cookie 池")
            return True

    # ------------------------------------------------------------------ 增删改查
    def _upsert_locked(self, cookie: str, source: str, activate: bool = True) -> Tuple[CookieEntry, bool, bool]:
        """返回 (entry, created, changed)。"""
        cleaned = normalize_cookie(cookie)
        if not cleaned:
            raise ValueError("Cookie 为空或格式不正确（应形如 name=value; name2=value2）")
        key = session_key(cleaned)
        existing: Optional[CookieEntry] = None
        for entry in self._entries.values():
            if session_key(entry.cookie) == key:
                existing = entry
                break

        # 同一设备（相同 a1）重新登录后 web_session 会变化：
        # 如果该设备原有的槽位已经失效，直接复用它，避免失效条目无限累积。
        if existing is None:
            a1 = parse_cookie_string(cleaned).get("a1")
            if a1:
                stale = [
                    entry
                    for entry in self._entries.values()
                    if entry.status == STATUS_INVALID
                    and parse_cookie_string(entry.cookie).get("a1") == a1
                ]
                if len(stale) == 1:
                    existing = stale[0]

        if existing is not None:
            changed = False
            cookie_changed = existing.cookie != cleaned
            if cookie_changed:
                existing.cookie = cleaned
                changed = True
            # 主动导入（activate=True）或凭据内容发生变化时恢复为 active
            if (activate or cookie_changed) and (
                existing.status != STATUS_ACTIVE or existing.cooldown_until is not None or existing.fail_count
            ):
                existing.status = STATUS_ACTIVE
                existing.cooldown_until = None
                existing.fail_count = 0
                existing.last_error = None
                changed = True
            if existing.source != source:
                existing.source = source
                changed = True
            return existing, False, changed

        entry_id = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        suffix = 1
        while entry_id in self._entries:
            entry_id = hashlib.sha1(f"{key}#{suffix}".encode("utf-8")).hexdigest()[:12]
            suffix += 1
        entry = CookieEntry(id=entry_id, cookie=cleaned, source=source, status=STATUS_ACTIVE)
        self._entries[entry.id] = entry
        return entry, True, True

    def upsert(self, cookie: str, source: str = "api") -> Tuple[CookieEntry, bool]:
        """新增或刷新 Cookie；返回 (entry 副本, 是否新建)。"""
        with self._lock:
            self.reload_if_changed()
            entry, created, changed = self._upsert_locked(cookie, source, activate=True)
            if changed:
                self._save_locked()
            return replace(entry), created

    def acquire(self, exclude: Optional[set[str]] = None) -> Optional[CookieEntry]:
        """按最久未使用优先，取出一个可用 Cookie（不修改其内容）。"""
        with self._lock:
            self.reload_if_changed()
            now = time.time()
            changed = False
            candidates: List[CookieEntry] = []
            for entry in self._entries.values():
                if exclude and entry.id in exclude:
                    continue
                if entry.status == STATUS_COOLDOWN:
                    if entry.cooldown_until is None or entry.cooldown_until <= now:
                        entry.status = STATUS_ACTIVE
                        entry.cooldown_until = None
                        entry.last_error = None
                        changed = True
                    else:
                        continue
                if entry.status != STATUS_ACTIVE:
                    continue
                candidates.append(entry)
            if changed:
                self._save_locked()
            if not candidates:
                return None
            candidates.sort(key=lambda e: (e.last_used or 0.0, e.added_at))
            chosen = candidates[0]
            chosen.last_used = now
            return replace(chosen)

    def peek_cookie(self) -> Optional[str]:
        """不更新使用记录，取一个当前可用的 Cookie 字符串（用于短链解析等）。"""
        with self._lock:
            self.reload_if_changed()
            now = time.time()
            candidates = [
                entry
                for entry in self._entries.values()
                if entry.status == STATUS_ACTIVE
                or (entry.status == STATUS_COOLDOWN and (entry.cooldown_until is None or entry.cooldown_until <= now))
            ]
            if not candidates:
                return None
            candidates.sort(key=lambda e: (e.last_used or 0.0, e.added_at))
            return candidates[0].cookie

    def update_cookie(self, entry_id: str, new_cookie: str) -> None:
        cleaned = normalize_cookie(new_cookie)
        if not cleaned:
            return
        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None or entry.cookie == cleaned:
                return
            entry.cookie = cleaned
            self._save_locked()

    def record_success(self, entry_id: str) -> None:
        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                return
            entry.status = STATUS_ACTIVE
            entry.fail_count = 0
            entry.last_ok = time.time()
            entry.last_error = None
            entry.cooldown_until = None
            self._save_locked()

    def record_failure(
        self,
        entry_id: str,
        *,
        permanent: bool = False,
        cooldown: Optional[float] = None,
        detail: str = "",
    ) -> None:
        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                return
            now = time.time()
            entry.fail_count += 1
            entry.last_fail = now
            entry.last_error = (detail or "")[:200]
            if permanent:
                entry.status = STATUS_INVALID
                entry.cooldown_until = None
            elif cooldown and cooldown > 0:
                entry.status = STATUS_COOLDOWN
                # 多次失败指数退避，但不超过风控冷却上限
                multiplier = 2 ** min(entry.fail_count - 1, 4)
                wait = min(float(cooldown) * multiplier, float(max(cooldown, self._risk_cooldown)))
                entry.cooldown_until = now + wait
            self._save_locked()

    def record_validation(self, entry_id: str, ok: bool, detail: str) -> None:
        """应用一次 Cookie 有效性探测的结果。"""
        if ok:
            self.record_success(entry_id)
            return
        if detail.startswith("rate_limited") or detail in ("http_429", "http_461", "http_471", "http_403"):
            # 403/429/461 多为风控或出口 IP 问题，冷却后仍可恢复，不永久判死 Cookie
            self.record_failure(entry_id, cooldown=self._risk_cooldown, detail=detail)
        elif detail in ("login_redirect", "not_logged_in", "http_401"):
            self.record_failure(entry_id, permanent=True, detail=detail)
        else:
            # 网络错误 / 5xx / 无法确认：只记录错误，不贸然把 Cookie 判死
            self.record_failure(entry_id, detail=detail)

    def get(self, entry_id: str) -> Optional[CookieEntry]:
        with self._lock:
            entry = self._entries.get(entry_id)
            return replace(entry) if entry else None

    def info_for(self, entry_id: str) -> Optional[Dict[str, Any]]:
        """返回单个 Cookie 的脱敏状态信息（不含 Cookie 值）。"""
        with self._lock:
            entry = self._entries.get(entry_id)
            return self._entry_info(entry) if entry else None

    def list_entries(self) -> List[CookieEntry]:
        with self._lock:
            self.reload_if_changed()
            return [replace(entry) for entry in self._entries.values()]

    # ------------------------------------------------------------------ 状态信息
    def _entry_info(self, entry: CookieEntry) -> Dict[str, Any]:
        mapping = parse_cookie_string(entry.cookie)
        now = time.time()
        cooldown_remaining = None
        if entry.status == STATUS_COOLDOWN and entry.cooldown_until:
            cooldown_remaining = max(0, int(entry.cooldown_until - now))
        return {
            "id": entry.id,
            "source": entry.source,
            "status": entry.status,
            "cookie_names": sorted(mapping.keys()),
            "has_web_session": bool(mapping.get("web_session")),
            "has_a1": bool(mapping.get("a1")),
            "fail_count": entry.fail_count,
            "added_at": entry.added_at,
            "last_used": entry.last_used,
            "last_ok": entry.last_ok,
            "last_fail": entry.last_fail,
            "cooldown_remaining": cooldown_remaining,
            "last_error": entry.last_error,
        }

    def counts(self) -> Dict[str, int]:
        with self._lock:
            now = time.time()
            active = cooldown = invalid = 0
            for entry in self._entries.values():
                status = entry.status
                if status == STATUS_COOLDOWN and (entry.cooldown_until is None or entry.cooldown_until <= now):
                    status = STATUS_ACTIVE
                if status == STATUS_ACTIVE:
                    active += 1
                elif status == STATUS_COOLDOWN:
                    cooldown += 1
                else:
                    invalid += 1
            return {"total": len(self._entries), "active": active, "cooldown": cooldown, "invalid": invalid}

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            self.reload_if_changed()
            counts = self.counts()
            return {
                **counts,
                "store_file": str(self.store_path),
                "entries": [self._entry_info(entry) for entry in self._entries.values()],
            }
