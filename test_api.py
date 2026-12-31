"""
手动冒烟测试脚本：检查正在运行的 API 服务是否正常。

用法：
    python test_api.py
    # 可选：提供真实作品链接（需带 xsec_token）来验证真实解析链路
    set TEST_XHS_URL=https://www.xiaohongshu.com/explore/<id>?xsec_token=...
    python test_api.py

注意：真实提取成功取决于当前 Cookie/网络是否有效；脚本不再把演示数据当成功结果。
"""
import asyncio
import os
import sys
from datetime import datetime

import httpx

BASE_URL = os.getenv("TEST_API_BASE", "http://127.0.0.1:5556").rstrip("/")


async def _request(client: httpx.AsyncClient, method: str, path: str, **kwargs):
    response = await client.request(method, BASE_URL + path, **kwargs)
    try:
        body = response.json()
    except ValueError:
        body = response.text
    return response, body


async def test_health(client: httpx.AsyncClient) -> bool:
    print("\n[1] 健康检查")
    response, body = await _request(client, "GET", "/api/v1/health")
    print(f"    状态码: {response.status_code} | 响应: {body}")
    if response.status_code == 200 and isinstance(body, dict) and body.get("status") == "healthy":
        cookies = body.get("cookies") or {}
        if cookies.get("active", 0) == 0:
            print("    提示: 当前没有可用 Cookie，真实提取可能被要求登录")
        return True
    return False


async def test_config(client: httpx.AsyncClient) -> bool:
    print("\n[2] 配置信息")
    response, body = await _request(client, "GET", "/api/v1/config")
    print(f"    状态码: {response.status_code}")
    if response.status_code == 200 and isinstance(body, dict):
        for key, value in body.items():
            print(f"    {key}: {value}")
        return True
    print(f"    响应: {body}")
    return False


async def test_echo_and_demo(client: httpx.AsyncClient) -> bool:
    print("\n[3] 测试端点 /test/echo 与 /test/xhs-demo")
    echo_resp, echo_body = await _request(client, "POST", "/api/v1/test/echo", params={"message": "hello"})
    demo_resp, demo_body = await _request(client, "POST", "/api/v1/test/xhs-demo")
    ok = (
        echo_resp.status_code == 200
        and isinstance(echo_body, dict)
        and "hello" in echo_body.get("message", "")
        and demo_resp.status_code == 200
        and isinstance(demo_body, dict)
    )
    print(f"    echo: {echo_resp.status_code} | demo: {demo_resp.status_code} | {'OK' if ok else 'FAIL'}")
    return ok


async def test_real_extract(client: httpx.AsyncClient, url: str) -> bool:
    print("\n[4] 真实作品提取（TEST_XHS_URL）")
    response, body = await _request(
        client,
        "POST",
        "/api/v1/xhs/detail",
        json={"url": url, "download": False},
        timeout=60.0,
    )
    print(f"    状态码: {response.status_code}")
    if not isinstance(body, dict):
        print(f"    响应: {body}")
        return False
    print(f"    success: {body.get('success')} | message: {body.get('message')}")
    if body.get("success") and isinstance(body.get("data"), dict):
        work = body["data"]
        print(f"    作品ID: {work.get('作品ID')}")
        print(f"    作品标题: {work.get('作品标题')}")
        print(f"    作者: {work.get('作者昵称')}")
        print(f"    作品类型: {work.get('作品类型')}")
        print(f"    下载地址数量: {len(work.get('下载地址') or [])}")
        return True
    print(f"    error_code: {body.get('error_code')}")
    print("    提示: 400=链接无效, 404=链接缺少/过期 xsec_token 或作品不可见, 502=需要登录, 503=触发风控")
    return False


async def main() -> int:
    print("=" * 64)
    print("XHS Download API 冒烟测试")
    print(f"服务地址: {BASE_URL}")
    print(f"测试时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 64)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                await client.get(BASE_URL + "/api/v1/health")
            except Exception as exc:  # noqa: BLE001
                print(f"\n无法连接到 API 服务: {exc}")
                print("请先运行: python run_waitress.py")
                return 1

            results = []
            results.append(("健康检查", await test_health(client)))
            results.append(("配置信息", await test_config(client)))
            results.append(("测试端点", await test_echo_and_demo(client)))

            test_url = os.getenv("TEST_XHS_URL", "").strip()
            if test_url:
                results.append(("真实提取", await test_real_extract(client, test_url)))
            else:
                print("\n[4] 真实作品提取: 已跳过（设置环境变量 TEST_XHS_URL 后可验证）")
    except Exception as exc:  # noqa: BLE001
        print(f"\n测试过程中出现异常: {exc}")
        return 1

    print("\n" + "=" * 64)
    passed = 0
    for name, ok in results:
        print(f"{'PASS' if ok else 'FAIL'} - {name}")
        passed += int(ok)
    print(f"通过: {passed}/{len(results)}")
    print("=" * 64)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
