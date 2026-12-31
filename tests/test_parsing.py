"""解析层单元测试：JS 状态提取、嵌套花括号、undefined、字段映射、链接识别。"""
from __future__ import annotations

from app.core.parsing import (
    build_work_data,
    extract_initial_state,
    extract_links,
    extract_note_id,
    find_note,
    has_xsec_token,
    is_login_url,
    is_not_found_url,
    sanitize_filename,
)
from tests.helpers import NOTE_ID, image_note, video_note

# 模拟小红书的真实页面状态：含 undefined、嵌套花括号、字符串里的括号/引号/undefined、转义换行
STATE_JS = r'''{
  "user": {"loggedIn": true, "userInfo": {"userId": undefined, "redId": undefined}},
  "note": {
    "noteDetailMap": {
      "64a771f3000000002b038d17": {
        "comments": {"list": [], "hasMore": true},
        "note": {
          "noteId": "64a771f3000000002b038d17",
          "type": "video",
          "title": "测试标题 {含花括号} \"引号\" undefined",
          "desc": "第一行描述\n第二行",
          "time": 1700000000000,
          "interactInfo": {"likedCount": "1.2万", "collectedCount": 345, "commentCount": "", "shareCount": "67"},
          "user": {"userId": "5e34cd858944675eb95b706", "nickname": "测试作者"},
          "tagList": [{"name": "旅行"}, {"name": "美食"}],
          "imageList": [
            {"urlDefault": "https://img.example/1.jpg", "livePhoto": false},
            {"urlDefault": "https://img.example/2.jpg", "livePhoto": true, "stream": {"h264": [{"masterUrl": "https://live.example/2.mp4", "bitrate": 100}]}}
          ],
          "video": {"media": {"stream": {"h264": [{"masterUrl": "https://video.example/low.mp4", "bitrate": 1000}, {"masterUrl": "https://video.example/high.mp4", "bitrate": 2000}], "h265": [{"masterUrl": "https://video.example/h265.mp4", "bitrate": 3000}]}}}
        }
      },
      "undefined": {"note": {}}
    }
  }
}'''


def test_extract_initial_state_handles_undefined_and_nested_braces():
    html = f"<html><script>window.__INITIAL_STATE__ = {STATE_JS};</script></html>"
    state = extract_initial_state(html)
    assert state is not None
    assert state["user"]["loggedIn"] is True
    assert state["user"]["userInfo"]["userId"] is None
    note = find_note(state, NOTE_ID)
    assert note is not None
    # 字符串内部的 { } "" undefined 不得被破坏
    assert note["title"] == '测试标题 {含花括号} "引号" undefined'
    assert note["desc"] == "第一行描述\n第二行"


def test_extract_initial_state_returns_none_without_state():
    assert extract_initial_state("<html><body>captcha</body></html>") is None
    assert extract_initial_state("window.__INITIAL_STATE__ = undefined;") is None
    assert extract_initial_state("") is None


def test_find_note_skips_empty_placeholder():
    state = {"note": {"noteDetailMap": {"undefined": {"note": {}}}}}
    assert find_note(state) is None
    assert find_note(state, NOTE_ID) is None
    assert find_note(None) is None


def test_find_note_recursive_fallback():
    state = {"some": {"nested": {"noteId": "abc123", "title": "递归", "interactInfo": {"likedCount": "1"}}}}
    note = find_note(state, "abc123")
    assert note is not None and note["title"] == "递归"


def test_build_work_data_video_mapping():
    state = extract_initial_state(f"<script>window.__INITIAL_STATE__={STATE_JS}</script>")
    note = find_note(state, NOTE_ID)
    work = build_work_data(note, page_url="https://www.xiaohongshu.com/explore/" + NOTE_ID, note_id=NOTE_ID)
    assert work["作品ID"] == NOTE_ID
    assert work["作品类型"] == "视频"
    # 优先 h264 中码率最高的流
    assert work["下载地址"] == ["https://video.example/high.mp4"]
    assert work["图片地址"] == ["https://img.example/1.jpg", "https://img.example/2.jpg"]
    assert work["动图地址"] == [None, "https://live.example/2.mp4"]
    assert work["点赞数量"] == "1.2万"
    assert work["收藏数量"] == "345"
    assert work["评论数量"] == "0"
    assert work["分享数量"] == "67"
    assert work["作者昵称"] == "测试作者"
    assert work["作者ID"] == "5e34cd858944675eb95b706"
    assert work["作品标签"] == ["旅行", "美食"]
    assert work["发布时间"] == "2023-11-15 06:13:20"
    assert work["获取状态"] == "成功"


def test_build_work_data_images_and_live_photo():
    work = build_work_data(image_note(live=True, count=2), note_id=NOTE_ID)
    assert work["作品类型"] == "图集"
    assert work["下载地址"] == ["https://img.example/1.jpg", "https://img.example/2.jpg"]
    assert work["动图地址"] == ["https://live.example/1.mp4", None]
    assert work["作者昵称"] == "作者2"

    single = build_work_data(image_note(count=1), note_id=NOTE_ID)
    assert single["作品类型"] == "图文"
    assert "动图地址" not in single


def test_build_work_data_fallbacks():
    work = build_work_data(video_note(), note_id=NOTE_ID)
    assert work["下载地址"] == ["https://video.example/high.mp4"]
    # 描述转标题
    note = image_note()
    note["title"] = ""
    note["desc"] = "只有描述没有标题\n第二行"
    work = build_work_data(note, note_id=NOTE_ID)
    assert work["作品标题"] == "只有描述没有标题"
    # 空 note 不崩溃
    empty = build_work_data({}, note_id="x")
    assert empty["作品ID"] == "x"
    assert empty["下载地址"] == []


def test_extract_links_from_share_text():
    text = "复制本条信息 http://xhslink.com/a/AbC123，打开【小红书】查看精彩内容！"
    assert extract_links(text) == ["http://xhslink.com/a/AbC123"]

    text2 = "看这个 https://www.xiaohongshu.com/explore/64a771f3000000002b038d17?xsec_token=ABiZBO7V=&xsec_source=pc_feed。"
    links = extract_links(text2)
    assert links == [
        "https://www.xiaohongshu.com/explore/64a771f3000000002b038d17?xsec_token=ABiZBO7V=&xsec_source=pc_feed"
    ]

    assert extract_links("www.xiaohongshu.com/discovery/item/" + NOTE_ID) == [
        "https://www.xiaohongshu.com/discovery/item/" + NOTE_ID
    ]
    assert extract_links("https://www.rednote.com/explore/" + NOTE_ID + "?xsec_token=t") == [
        "https://www.rednote.com/explore/" + NOTE_ID + "?xsec_token=t"
    ]
    assert extract_links(NOTE_ID) == ["https://www.xiaohongshu.com/explore/" + NOTE_ID]
    assert extract_links("https://www.baidu.com/something") == []
    assert extract_links("") == []


def test_extract_note_id_variants():
    assert extract_note_id(f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=x") == NOTE_ID
    assert extract_note_id(f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID}") == NOTE_ID
    assert extract_note_id(f"https://www.xiaohongshu.com/user/profile/5e34cd858944675eb95b706/{NOTE_ID}?xsec_token=x") == NOTE_ID
    assert extract_note_id("https://www.xiaohongshu.com/user/profile/5e34cd858944675eb95b706") is None
    assert extract_note_id("https://www.xiaohongshu.com/explore") is None
    assert has_xsec_token(f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=abc") is True
    assert has_xsec_token(f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=") is False


def test_url_classifiers():
    assert is_login_url("https://www.rednote.com/login?redirectPath=http%3A%2F%2Fwww.rednote.com%2Fexplore")
    assert is_login_url("https://www.xiaohongshu.com/login") is True
    assert is_login_url(f"https://www.xiaohongshu.com/explore/{NOTE_ID}") is False

    assert is_not_found_url("https://www.rednote.com/404?source=/404/sec_HTPjSIOy") is True
    assert is_not_found_url("https://www.xiaohongshu.com/404/sec_abc?error_code=300031") is True
    assert is_not_found_url(f"https://www.xiaohongshu.com/explore/{NOTE_ID}") is False


def test_sanitize_filename():
    assert sanitize_filename('a/b\\c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"
    assert sanitize_filename("  ...  ") == "untitled"
    assert sanitize_filename("CON") == "_CON"
    assert len(sanitize_filename("x" * 200, 60)) == 60
