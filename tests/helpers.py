"""测试公共工具：构造真实的 note 结构、页面状态与测试配置。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from app.core.config import Settings

NOTE_ID = "64a771f3000000002b038d17"
OTHER_NOTE_ID = "75b88204000000003c149e28"


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: Dict[str, Any] = {
        "_env_file": None,
        "STATE_DIR": str(tmp_path / "data"),
        "WORK_PATH": str(tmp_path),
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "FOLDER_NAME": "Download",
        "COOKIE_CHECK_INTERVAL": 0,
        "REQUEST_INTERVAL": 0,
        "RETRY_BACKOFF_BASE": 0,
        "RETRY_BACKOFF_MAX": 0,
        "BROWSER_ENABLED": False,
        "BROWSER_AUTO_REFRESH": False,
        "TIMEOUT": 5,
    }
    defaults.update(overrides)
    defaults["_env_file"] = None
    return Settings(**defaults)


def video_note(note_id: str = NOTE_ID, **overrides: Any) -> Dict[str, Any]:
    note: Dict[str, Any] = {
        "noteId": note_id,
        "type": "video",
        "title": "测试视频标题",
        "desc": "描述内容\n第二行",
        "time": 1700000000000,
        "interactInfo": {
            "likedCount": "1.2万",
            "collectedCount": "345",
            "commentCount": "",
            "shareCount": "67",
        },
        "user": {"userId": "5e34cd858944675eb95b706", "nickname": "测试作者"},
        "tagList": [{"name": "旅行"}, {"name": "美食"}],
        "imageList": [{"urlDefault": "https://img.example/cover.jpg"}],
        "video": {
            "media": {
                "stream": {
                    "h264": [
                        {"masterUrl": "https://video.example/low.mp4", "bitrate": 1000, "quality": 1},
                        {"masterUrl": "https://video.example/high.mp4", "bitrate": 2000, "quality": 1},
                    ],
                    "h265": [{"masterUrl": "https://video.example/h265.mp4", "bitrate": 3000}],
                }
            }
        },
    }
    note.update(overrides)
    return note


def image_note(note_id: str = NOTE_ID, *, live: bool = False, count: int = 2) -> Dict[str, Any]:
    images = []
    for index in range(1, count + 1):
        item: Dict[str, Any] = {"urlDefault": f"https://img.example/{index}.jpg"}
        if live and index == 1:
            item["livePhoto"] = True
            item["stream"] = {"h264": [{"masterUrl": "https://live.example/1.mp4", "bitrate": 500}]}
        images.append(item)
    return {
        "noteId": note_id,
        "type": "normal",
        "title": "图文标题",
        "desc": "desc",
        "time": 1700000000,
        "interactInfo": {"likedCount": "10"},
        "user": {"userId": "u1", "nickname": "作者2"},
        "imageList": images,
        "tagList": [],
    }


def state_page(
    note: Optional[Dict[str, Any]] = None,
    *,
    note_id: str = NOTE_ID,
    logged_in: bool = True,
    extra_state: Optional[Dict[str, Any]] = None,
) -> str:
    state: Dict[str, Any] = {"user": {"loggedIn": logged_in, "userInfo": {}}}
    if note is not None:
        state["note"] = {
            "noteDetailMap": {
                note_id: {"note": note},
                "undefined": {"note": {}},
            }
        }
    if extra_state:
        state.update(extra_state)
    payload = json.dumps(state, ensure_ascii=False)
    return (
        "<!doctype html><html><head><title>test</title></head><body>"
        f"<script>window.__INITIAL_STATE__={payload}</script></body></html>"
    )
