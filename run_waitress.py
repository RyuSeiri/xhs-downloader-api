"""
使用 Uvicorn ASGI 服务器运行 FastAPI 应用

说明：虽然文件名叫 run_waitress.py，但实际使用的是 Uvicorn（FastAPI 的推荐 ASGI 服务器）。
必须保持单进程（workers=1）：Cookie 池、限速器和浏览器状态都在进程内维护，
多 worker 会让后台 Cookie 维护重复执行并可能触发风控。
"""
from logo import print_logo
from app.core.config import settings
from app.main import app
import uvicorn


if __name__ == "__main__":
    print_logo()
    access_host = "127.0.0.1" if settings.API_HOST == "0.0.0.0" else settings.API_HOST
    print()
    print("📚 API文档地址:")
    print(f"   - Swagger UI: http://{access_host}:{settings.API_PORT}/docs")
    print(f"   - ReDoc:      http://{access_host}:{settings.API_PORT}/redoc")
    print()
    print("⚠️  停止服务: Ctrl+C")
    print()

    uvicorn.run(
        app,
        host=settings.API_HOST,
        port=settings.API_PORT,
        log_level=settings.API_LOG_LEVEL.lower(),
        reload=False,
        workers=1,
    )
