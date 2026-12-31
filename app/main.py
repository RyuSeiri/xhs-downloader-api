"""FastAPI 主应用配置"""
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from app.api.routes import router
from app.core.config import settings
from app.core.logger import logger
from app.core.xhs_service import XHSService


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动时创建服务与后台 Cookie 维护任务，关闭时释放连接/浏览器。"""
    service = XHSService(settings)
    app.state.xhs_service = service
    await service.start()

    access_host = "127.0.0.1" if settings.API_HOST == "0.0.0.0" else settings.API_HOST
    logger.info("╔═══════════════════════════════════════════════════════════╗")
    logger.info("║                   🎬 XHS Download API                     ║")
    logger.info("║              小红书作品解析与下载 - API 服务启动           ║")
    logger.info("╚═══════════════════════════════════════════════════════════╝")
    logger.info(f"📌 服务地址: http://{access_host}:{settings.API_PORT}")
    logger.info(f"📚 API文档:  http://{access_host}:{settings.API_PORT}/docs")
    if settings.COOKIE_CHECK_INTERVAL > 0:
        logger.info(
            f"🔄 Cookie 后台维护已启用：每 {settings.COOKIE_CHECK_INTERVAL}s 校验一次"
            + ("，并尝试从浏览器配置刷新" if settings.BROWSER_AUTO_REFRESH else "")
        )
    try:
        yield
    finally:
        await service.close()
        logger.info("🛑 API 服务已关闭")


def create_app() -> FastAPI:
    """创建并配置FastAPI应用"""

    app = FastAPI(
        title=settings.API_TITLE,
        description=settings.API_DESCRIPTION,
        version=settings.API_VERSION,
        debug=settings.API_DEBUG,
        lifespan=lifespan,
    )

    # 添加CORS中间件 - 允许跨域请求
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 包含路由
    app.include_router(router, prefix="/api/v1")

    # 根路由 - 重定向到文档
    @app.get("/", tags=["Info"])
    async def root():
        """重定向到API文档"""
        logger.info("访问根路由，重定向到文档")
        return RedirectResponse(url="/docs")

    return app


# 创建全局应用实例
app = create_app()
