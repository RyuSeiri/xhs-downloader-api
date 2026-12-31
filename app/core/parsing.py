"""小红书链接解析、页面数据提取与字段归一化。

本模块不依赖网络和第三方库，便于单独测试。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

_SHANGHAI_TZ = timezone(timedelta(hours=8))

# ---------------------------------------------------------------------------
# 链接
# ---------------------------------------------------------------------------

# 匹配分享文本中的小红书/RedNote/短链 URL（支持不带协议头）
_URL_IN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:[A-Za-z0-9-]+\.)*(?:xiaohongshu\.com|rednote\.com|xhslink\.com|xhslink\.cn)"
    r"/[^\s<>\"'，。；、！？）】》」』]+",
    re.IGNORECASE,
)
_TRAILING_PUNCT = ".,;:!?)]}>'\"，。；：！？）】》」』"
_BARE_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_NOTE_PATH_RES = (
    re.compile(r"/user/profile/[0-9A-Za-z]+/([0-9A-Za-z]{16,32})(?:/|$)"),
    re.compile(r"/(?:explore|discovery/item|search_result)/([0-9A-Za-z]{16,32})(?:/|$)"),
)
_SHORT_DOMAINS = ("xhslink.com", "xhslink.cn")
_NOTE_DOMAINS = ("xiaohongshu.com", "rednote.com")


def _normalize_host(host: str) -> str:
    host = (host or "").lower().strip()
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    if ":" in host:
        host = host.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def host_kind(url: str) -> Optional[str]:
    """返回链接类型：'note'（站内链接）/ 'short'（短链）/ None（不支持）。"""
    try:
        from urllib.parse import urlparse

        host = _normalize_host(urlparse(url).netloc)
    except Exception:
        return None
    for domain in _NOTE_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "note"
    for domain in _SHORT_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "short"
    return None


def is_supported_link(url: str) -> bool:
    return host_kind(url) is not None


def is_short_link(url: str) -> bool:
    return host_kind(url) == "short"


def extract_note_id(url: str) -> Optional[str]:
    """从 /explore/{id}、/discovery/item/{id}、/user/profile/{uid}/{id} 等路径提取作品 ID。"""
    try:
        from urllib.parse import urlparse

        path = urlparse(url).path
    except Exception:
        return None
    for pattern in _NOTE_PATH_RES:
        match = pattern.search(path)
        if match:
            return match.group(1)
    return None


def has_xsec_token(url: str) -> bool:
    try:
        from urllib.parse import parse_qs, urlparse

        return bool((parse_qs(urlparse(url).query).get("xsec_token") or [""])[0].strip())
    except Exception:
        return False


def extract_links(text: str, base_url: str = "https://www.xiaohongshu.com") -> List[str]:
    """从分享文本/链接中提取小红书链接列表。

    支持：
    - 完整链接与分享文案（尾部中文标点会被清理）
    - 不带协议头的链接（如 www.xiaohongshu.com/explore/...、xhslink.com/...）
    - 24 位十六进制作品 ID
    """
    if not text:
        return []
    text = text.strip()
    if _BARE_ID_RE.match(text):
        return [f"{base_url.rstrip('/')}/explore/{text}"]

    links: List[str] = []
    seen = set()
    for match in _URL_IN_TEXT_RE.finditer(text):
        raw = match.group(0).rstrip(_TRAILING_PUNCT)
        if not raw:
            continue
        if not raw.lower().startswith(("http://", "https://")):
            raw = "https://" + raw
        if raw in seen or not is_supported_link(raw):
            continue
        seen.add(raw)
        links.append(raw)

    if not links:
        candidate = text.rstrip(_TRAILING_PUNCT)
        if candidate.lower().startswith(("http://", "https://")) and is_supported_link(candidate):
            links.append(candidate)
    return links


def is_login_url(url: str) -> bool:
    """判断最终 URL 是否落在登录页。"""
    try:
        from urllib.parse import urlparse

        path = urlparse(url).path.lower()
    except Exception:
        return False
    return path == "/login" or path.startswith("/login/") or path.startswith("/website-login")


def is_not_found_url(url: str) -> bool:
    """判断最终 URL 是否为小红书/RedNote 的 404 页（其 HTTP 状态码仍可能是 200）。"""
    try:
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(url)
        path = parsed.path.lower()
        query = parse_qs(parsed.query)
    except Exception:
        return False
    if path.startswith("/404") or "/404/" in path:
        return True
    if "error_code=300031" in parsed.query or "300031" in (query.get("error_code") or []):
        return True
    return False


# ---------------------------------------------------------------------------
# window.__INITIAL_STATE__ 解析
# ---------------------------------------------------------------------------

_STATE_MARK_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")


def _slice_balanced_object(text: str, start: int) -> Optional[str]:
    """从 start 处的 '{' 开始做括号配对（跳过字符串内容），返回完整对象字面量。"""
    if start >= len(text) or text[start] != "{":
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _js_literals_to_json(raw: str) -> str:
    """把 JS 对象字面量里的 undefined / NaN / Infinity 转成 JSON 兼容的 null（不触碰字符串内部）。"""
    out: List[str] = []
    index = 0
    length = len(raw)
    in_string = False
    escaped = False
    literals = ("undefined", "NaN", "Infinity")

    while index < length:
        char = raw[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        replaced = False
        for literal in literals:
            if raw.startswith(literal, index):
                before = raw[index - 1] if index > 0 else ""
                after_pos = index + len(literal)
                after = raw[after_pos] if after_pos < length else ""
                if (before.isalnum() or before in "_$") or (after.isalnum() or after in "_$"):
                    continue
                if literal == "Infinity" and out and out[-1] in ("-", "+"):
                    out.pop()  # -Infinity / +Infinity 不是合法 JSON，直接替换为 null
                out.append("null")
                index = after_pos
                replaced = True
                break
        if replaced:
            continue
        out.append(char)
        index += 1

    return "".join(out)


def extract_initial_state(html: str) -> Optional[Dict[str, Any]]:
    """从 HTML 中提取 window.__INITIAL_STATE__ 对象。

    小红书页面内是 JS 对象字面量（含 undefined、嵌套花括号、字符串里的括号），
    不能使用简单的非贪婪正则。
    """
    if not html:
        return None
    match = _STATE_MARK_RE.search(html)
    if not match:
        return None
    position = match.end()
    while position < len(html) and html[position].isspace():
        position += 1
    raw = _slice_balanced_object(html, position)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        try:
            data = json.loads(_js_literals_to_json(raw))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# 作品数据定位与字段映射
# ---------------------------------------------------------------------------


def _note_is_usable(note: Any) -> bool:
    if not isinstance(note, dict) or not note:
        return False
    if note.get("noteId") or note.get("id"):
        return True
    for key in ("title", "desc", "imageList", "video", "interactInfo", "user", "tagList"):
        if note.get(key):
            return True
    return False


def find_note(state: Any, note_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """在页面状态中定位作品详情对象。

    标准结构：state["note"]["noteDetailMap"][noteId]["note"]
    找不到时再做一次有限深度的递归兜底，兼容 RedNote / 改版结构。
    """
    if not isinstance(state, dict):
        return None

    note_store = state.get("note")
    if isinstance(note_store, dict):
        detail_map = note_store.get("noteDetailMap")
        if isinstance(detail_map, dict):
            candidates: List[Dict[str, Any]] = []
            for key, entry in detail_map.items():
                if not isinstance(entry, dict):
                    continue
                note = entry.get("note")
                if not _note_is_usable(note):
                    continue
                candidates.append(note)
                current_id = str(note.get("noteId") or note.get("id") or key)
                if note_id and (current_id == note_id or str(key) == note_id):
                    return note
            if candidates:
                return candidates[0]

    # 递归兜底
    seen: set[int] = set()
    stack: List[Any] = [state]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if id(node) in seen:
                continue
            seen.add(id(node))
            candidate_id = node.get("noteId")
            if (
                isinstance(candidate_id, str)
                and _note_is_usable(node)
                and any(k in node for k in ("interactInfo", "imageList", "video", "user", "desc", "title"))
            ):
                if not note_id or candidate_id == note_id:
                    return node
            for value in node.values():
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            for value in node:
                if isinstance(value, (dict, list)):
                    stack.append(value)
    return None


def logged_in_from_state(state: Any) -> Optional[bool]:
    """从页面状态读取登录状态；没有该字段时返回 None。"""
    if not isinstance(state, dict):
        return None
    user = state.get("user")
    if isinstance(user, dict) and "loggedIn" in user:
        return bool(user.get("loggedIn"))
    return None


def _as_url(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    return None


def _to_number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _first_text(*values: Any, default: str = "") -> str:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            if value.strip():
                return value.strip()
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return default


def _format_time(value: Any) -> str:
    """把秒/毫秒时间戳或字符串格式化为北京时间。"""
    if value is None:
        return ""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ""
        if stripped.isdigit():
            value = int(stripped)
        else:
            return stripped
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number <= 0:
            return ""
        if number > 1e11:  # 毫秒
            number /= 1000.0
        try:
            return datetime.fromtimestamp(number, tz=_SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return ""
    return str(value)


def _pick_stream_url(stream: Any) -> Optional[str]:
    """从 XHS 视频流结构中挑选最合适的直链（优先 H.264，其次更高码率）。"""
    if not isinstance(stream, dict):
        return None
    for codec in ("h264", "h265", "av1", "h266"):
        items = stream.get(codec)
        if not isinstance(items, list):
            continue
        best_url: Optional[str] = None
        best_score = -1.0
        for item in items:
            if not isinstance(item, dict):
                continue
            url = _as_url(item.get("masterUrl") or item.get("master_url") or item.get("url"))
            if not url:
                continue
            score = _to_number(item.get("bitrate")) * 1000.0 + _to_number(item.get("quality"))
            if score > best_score:
                best_score = score
                best_url = url
        if best_url:
            return best_url
    return _as_url(stream.get("masterUrl") or stream.get("master_url") or stream.get("url"))


def _pick_image_url(image: Any) -> Optional[str]:
    if not isinstance(image, dict):
        return None
    for key in ("urlDefault", "url_default", "urlPre", "url_pre", "urlDefaultWebp", "url"):
        url = _as_url(image.get(key))
        if url:
            return url
    info_list = image.get("infoList") or image.get("info_list") or []
    if isinstance(info_list, list):
        for scene in ("WB_DFT", "CRD_WM_JPG", "WB_PRV", "CRD_WM_WEBP"):
            for entry in info_list:
                if isinstance(entry, dict) and entry.get("imageScene") == scene:
                    url = _as_url(entry.get("url"))
                    if url:
                        return url
        for entry in info_list:
            if isinstance(entry, dict):
                url = _as_url(entry.get("url"))
                if url:
                    return url
    return None


def _pick_live_url(image: Any) -> Optional[str]:
    """提取 Live Photo（动图）视频直链。"""
    if not isinstance(image, dict):
        return None
    stream_candidates: List[Any] = [image.get("stream")]
    live_photo = image.get("livePhoto")
    if isinstance(live_photo, dict):
        stream_candidates.append(live_photo.get("stream"))
        stream_candidates.append(live_photo)
    video = image.get("video")
    if isinstance(video, dict):
        stream_candidates.append((video.get("media") or {}).get("stream") if isinstance(video.get("media"), dict) else None)
        stream_candidates.append(video.get("stream"))
        stream_candidates.append(video)
    for stream in stream_candidates:
        if isinstance(stream, dict):
            url = _pick_stream_url(stream)
            if url:
                return url
    for key in ("livePhotoUrl", "live_photo_url", "videoUrl"):
        url = _as_url(image.get(key))
        if url:
            return url
    return None


def _dedupe(urls: List[str]) -> List[str]:
    result: List[str] = []
    seen = set()
    for url in urls:
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def build_work_data(note: Dict[str, Any], *, page_url: str = "", note_id: Optional[str] = None) -> Dict[str, Any]:
    """把 noteDetailMap 中的 note 对象映射成 API 返回的中文作品数据。"""
    if not isinstance(note, dict):
        note = {}
    work_id = str(note.get("noteId") or note.get("id") or note_id or "")
    description = str(note.get("desc") or "")
    raw_title = str(note.get("title") or "").strip()
    title = raw_title or (description.splitlines()[0][:60].strip() if description.strip() else "")

    user = note.get("user") if isinstance(note.get("user"), dict) else {}
    user_id = str(user.get("userId") or user.get("id") or user.get("user_id") or "")
    nickname = str(user.get("nickname") or user.get("nickName") or user.get("name") or "未知用户")

    interact = note.get("interactInfo") if isinstance(note.get("interactInfo"), dict) else {}

    def count(key: str) -> str:
        return _first_text(interact.get(key), note.get(key), default="0")

    tags: List[str] = []
    raw_tags = note.get("tagList") or note.get("tags") or []
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            if isinstance(tag, dict):
                name = tag.get("name")
                if isinstance(name, str) and name.strip():
                    tags.append(name.strip())
            elif isinstance(tag, str) and tag.strip():
                tags.append(tag.strip())

    # 视频
    video = note.get("video") if isinstance(note.get("video"), dict) else {}
    video_url: Optional[str] = None
    if video:
        media = video.get("media") if isinstance(video.get("media"), dict) else {}
        streams = []
        if isinstance(media.get("stream"), dict):
            streams.append(media.get("stream"))
        if isinstance(video.get("stream"), dict):
            streams.append(video.get("stream"))
        for stream in streams:
            video_url = _pick_stream_url(stream)
            if video_url:
                break
        if not video_url:
            video_url = _as_url(video.get("url") or video.get("masterUrl") or video.get("master_url"))

    # 图片 / 图集 / Live Photo
    image_urls: List[str] = []
    live_urls: List[Optional[str]] = []
    has_live = False
    images = note.get("imageList") if isinstance(note.get("imageList"), list) else []
    for image in images:
        if not isinstance(image, dict):
            continue
        image_url = _pick_image_url(image)
        live_url = _pick_live_url(image)
        if image_url:
            image_urls.append(image_url)
        if live_url or image.get("livePhoto") is True:
            has_live = True
        live_urls.append(live_url)

    is_video = bool(video_url) or str(note.get("type") or "").lower() == "video"
    if is_video:
        work_type = "视频"
        download_urls = _dedupe([video_url]) if video_url else []
    else:
        download_urls = _dedupe(image_urls)
        work_type = "图集" if len(image_urls) > 1 else "图文"

    data: Dict[str, Any] = {
        "作品ID": work_id,
        "作品链接": page_url or (f"https://www.xiaohongshu.com/explore/{work_id}" if work_id else ""),
        "作品标题": title,
        "作品描述": description,
        "作品类型": work_type,
        "作品标签": tags,
        "发布时间": _format_time(note.get("time") or note.get("createTime")),
        "点赞数量": count("likedCount"),
        "评论数量": count("commentCount"),
        "分享数量": count("shareCount"),
        "收藏数量": count("collectedCount"),
        "作者昵称": nickname,
        "作者ID": user_id,
        "作者链接": f"https://www.xiaohongshu.com/user/profile/{user_id}" if user_id else "",
        "下载地址": download_urls,
        "图片地址": _dedupe(image_urls),
        "获取状态": "成功",
    }
    if has_live:
        data["动图地址"] = live_urls
    return data


# ---------------------------------------------------------------------------
# 文件名处理
# ---------------------------------------------------------------------------

_ILLEGAL_FILENAME_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename(name: str, max_length: int = 60) -> str:
    """清理文件名中的非法字符并限制长度（Windows 兼容）。"""
    text = _ILLEGAL_FILENAME_RE.sub("_", str(name or ""))
    text = re.sub(r"\s+", " ", text).strip(" .")
    if len(text) > max_length:
        text = text[:max_length].rstrip(" .")
    if not text:
        return "untitled"
    if text.upper() in _WINDOWS_RESERVED:
        text = "_" + text
    return text
