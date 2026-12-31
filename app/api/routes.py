"""API路由 - 处理HTTP请求"""
from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.errors import XHSError
from app.core.logger import logger
from app.core.xhs_service import XHSService
from app.schemas.models import (
    BatchExtractParams,
    CookieImportParams,
    CookieRefreshParams,
    ExtractData,
    ExtractParams,
    HealthResponse,
)

router = APIRouter(tags=["XHS API"])

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def get_service(request: Request) -> XHSService:
    service = getattr(request.app.state, "xhs_service", None)
    if service is None:  # pragma: no cover - 正常由 lifespan 初始化
        raise HTTPException(status_code=503, detail="服务尚未初始化")
    return service


async def require_admin(request: Request) -> None:
    """写操作保护：配置了 ADMIN_API_KEY 则校验请求头；未配置则仅允许本机访问。"""
    expected = settings.ADMIN_API_KEY
    if expected:
        supplied = request.headers.get("X-API-Key") or ""
        if not supplied or not secrets.compare_digest(supplied, expected):
            raise HTTPException(status_code=401, detail="需要有效的 X-API-Key 请求头")
        return
    client_host = request.client.host if request.client else ""
    if client_host not in _LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=403,
            detail="未配置 ADMIN_API_KEY 时仅允许本机访问该接口；远程调用请先在 .env 中设置 ADMIN_API_KEY",
        )


def _redact_params(params: ExtractParams) -> ExtractParams:
    if params.cookie:
        return params.model_copy(update={"cookie": "***"})
    return params


def _error_response(exc: XHSError, params: Optional[ExtractParams] = None) -> JSONResponse:
    payload: Dict[str, Any] = {
        "message": str(exc),
        "params": _redact_params(params) if params is not None else None,
        "data": None,
        "success": False,
        "error_code": exc.code,
    }
    headers: Dict[str, str] = {}
    if exc.retry_after:
        headers["Retry-After"] = str(int(exc.retry_after))
    return JSONResponse(status_code=exc.status_code, content=jsonable_encoder(payload), headers=headers or None)


@router.get(
    "/health",
    summary="健康检查",
    description="检查API服务是否正常运行，并查看 Cookie 池可用数量",
    response_model=HealthResponse,
)
async def health_check(request: Request):
    """健康检查端点"""
    service = get_service(request)
    return HealthResponse(
        status="healthy",
        version=settings.API_VERSION,
        timestamp=datetime.now().isoformat(),
        cookies=service.pool.counts(),
    )


@router.post(
    "/xhs/detail",
    summary="获取作品数据及下载地址",
    description="""
    获取小红书作品的详细信息和下载地址

    **参数说明:**
    - **url**: 小红书作品链接/分享文本，必填（需包含 xsec_token 才能稳定访问）
    - **download**: 是否下载作品文件，可选，默认 False
    - **index**: 指定下载的图片序号（仅图文/图集生效），可选
    - **cookie**: 自定义 Cookie，可选；不传时自动使用 Cookie 池
    - **proxy**: 代理地址，可选
    - **skip**: 跳过已存在的下载文件，可选，默认 False

    **失败说明:**
    失败时返回 HTTP 4xx/5xx 与 `success=false`、`error_code`，不再返回演示数据
    """,
    response_model=ExtractData,
)
async def extract_work_detail(params: ExtractParams, request: Request):
    """获取作品详情"""
    service = get_service(request)
    logger.info(f"接收提取请求: {params.url[:160]}")
    try:
        work_data = await service.extract(
            url=params.url,
            download=params.download,
            index=params.index,
            cookie=params.cookie,
            proxy=params.proxy,
            skip=params.skip,
        )
    except XHSError as exc:
        logger.warning(f"提取失败 [{exc.code}]: {exc} | url={params.url[:120]}")
        return _error_response(exc, params)
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"提取过程中出现未预期错误: {exc}")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=jsonable_encoder(
                {
                    "message": "服务器内部错误，请查看服务日志",
                    "params": _redact_params(params),
                    "data": None,
                    "success": False,
                    "error_code": "INTERNAL_ERROR",
                }
            ),
        )

    if not work_data:
        return _error_response(XHSError("未获取到作品数据"), params)
    return ExtractData(
        message="获取小红书作品数据成功",
        params=_redact_params(params),
        data=work_data[0] if len(work_data) == 1 else work_data,
        success=True,
    )


@router.post(
    "/xhs/batch",
    summary="批量获取作品数据",
    description=f"""
    批量获取多个小红书作品的信息（请求体 JSON：urls、download、skip 等）

    **注意:** 逐个处理并自动限速；为降低风控概率，单次最多 {settings.BATCH_MAX_ITEMS} 个链接
    """,
)
async def extract_batch(params: BatchExtractParams, request: Request):
    """批量提取作品数据"""
    service = get_service(request)
    if len(params.urls) > settings.BATCH_MAX_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"单次批量最多 {settings.BATCH_MAX_ITEMS} 个链接，当前 {len(params.urls)} 个",
        )
    logger.info(f"接收批量提取请求: {len(params.urls)}个链接")
    results = []
    errors = []
    for url in params.urls:
        try:
            work_data = await service.extract(
                url=url,
                download=params.download,
                index=params.index,
                cookie=params.cookie,
                proxy=params.proxy,
                skip=params.skip,
            )
            results.extend(work_data)
        except XHSError as exc:
            logger.warning(f"批量提取单项失败 [{exc.code}]: {exc} | url={url[:120]}")
            errors.append({"url": url, "error_code": exc.code, "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"批量提取单项异常: {exc}")
            errors.append({"url": url, "error_code": "INTERNAL_ERROR", "message": "服务器内部错误"})
    logger.info(f"批量提取完成: 成功{len(results)}个，失败{len(errors)}个")
    return {
        "message": f"批量提取完成，成功获取{len(results)}个作品，失败{len(errors)}个",
        "data": results,
        "count": len(results),
        "failed": len(errors),
        "errors": errors,
        "success": len(errors) == 0,
    }


@router.get(
    "/config",
    summary="获取API配置信息",
    description="获取当前API的配置参数（不含敏感信息）",
)
async def get_config(request: Request):
    """获取配置信息"""
    service = get_service(request)
    return {
        "title": settings.API_TITLE,
        "version": settings.API_VERSION,
        "host": settings.API_HOST,
        "port": settings.API_PORT,
        "download_dir": str(settings.download_path),
        "timeout": settings.TIMEOUT,
        "max_retry": settings.MAX_RETRY,
        "request_interval": settings.REQUEST_INTERVAL,
        "max_concurrency": settings.MAX_CONCURRENCY,
        "has_proxy": bool(settings.PROXY),
        "has_cookie": bool(settings.COOKIE),
        "cookie_pool": service.pool.counts(),
        "browser_enabled": service.browser is not None,
        "browser_profile_ready": bool(service.browser and service.browser.profile_ready),
        "cookie_check_interval": settings.COOKIE_CHECK_INTERVAL,
    }


@router.get(
    "/cookies/status",
    summary="查看 Cookie 池状态",
    description="返回 Cookie 池中每个 Cookie 的状态（不包含 Cookie 值本身）",
)
async def cookies_status(request: Request):
    service = get_service(request)
    return service.pool.summary()


@router.post(
    "/cookies",
    summary="向 Cookie 池导入 Cookie",
    description="新增/刷新一个 Cookie；默认会立即校验登录状态。远程访问需配置 ADMIN_API_KEY 并携带 X-API-Key 请求头",
    dependencies=[Depends(require_admin)],
)
async def import_cookie(params: CookieImportParams, request: Request):
    service = get_service(request)
    try:
        info = await service.add_cookie(params.cookie, source=params.source or "api", validate=params.verify)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if params.verify:
        if info.get("valid"):
            message = "Cookie 已导入并通过登录校验"
        else:
            message = f"Cookie 已导入，但登录校验未通过（{info.get('validation')}），可能已过期"
    else:
        message = "Cookie 已导入（未校验）"
    return {"message": message, "cookie": info}


@router.post(
    "/cookies/refresh",
    summary="立即校验并刷新 Cookie 池",
    description="校验池中所有 Cookie 的登录状态；若已运行过 browser_login.py，还会尝试从浏览器配置刷新 Cookie。远程访问需 ADMIN_API_KEY",
    dependencies=[Depends(require_admin)],
)
async def refresh_cookies(request: Request, params: Optional[CookieRefreshParams] = None):
    service = get_service(request)
    refresh_browser = True if params is None else params.refresh_browser
    report = await service.run_maintenance(browser_refresh=refresh_browser)
    return report


@router.post(
    "/test/echo",
    summary="🔧 测试端点 (Swagger Execute 测试)",
    description="用于测试 Swagger UI 的 Execute 功能是否正常",
)
async def test_echo(message: str = "Hello XHS API"):
    """简单的回显测试端点"""
    return {
        "status": "success",
        "message": f"✅ 测试成功! 你发送的消息是: {message}",
        "timestamp": datetime.now().isoformat(),
        "note": "如果看到这个返回，说明 Swagger Execute 功能正常工作",
    }


@router.post(
    "/test/xhs-demo",
    summary="🎬 作品提取演示 (模拟数据)",
    description="演示作品提取功能，返回模拟数据（仅用于验证接口连通性）",
)
async def test_xhs_demo():
    """演示端点 - 返回模拟的作品数据"""
    demo_data = {
        "作品ID": "demo_123456",
        "作品链接": "https://www.xiaohongshu.com/explore/demo",
        "作品标题": "🎬 这是演示作品标题",
        "作品描述": "这是一个演示作品描述，用来测试API功能",
        "作品类型": "视频",
        "作品标签": ["演示", "测试", "API"],
        "发布时间": datetime.now().isoformat(),
        "点赞数量": "9999+",
        "评论数量": "888+",
        "分享数量": "666+",
        "收藏数量": "555+",
        "作者昵称": "API Demo Bot",
        "作者ID": "demo_author",
        "作者链接": "https://www.xiaohongshu.com/user/profile/demo_author",
        "下载地址": ["https://example.com/demo_video.mp4"],
        "图片地址": ["https://example.com/demo_image_1.jpg", "https://example.com/demo_image_2.jpg"],
        "获取状态": "演示数据",
    }
    return {
        "status": "success",
        "message": "✅ 演示数据返回成功",
        "data": demo_data,
        "note": "这是模拟数据。要获取真实数据，请使用 /api/v1/xhs/detail 端点并提供带 xsec_token 的真实小红书链接",
    }
