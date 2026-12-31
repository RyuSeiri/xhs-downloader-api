@echo off
chcp 65001 >nul
cls
echo.
echo ╔═══════════════════════════════════════════════════════════╗
echo ║                                                           ║
echo ║          ╔════╗     ╔═╗╔═╗                               ║
echo ║          ║    ║     ║ ║║ ║  XHS Download API            ║
echo ║          ║ λ  ║ λ λ ║ ║║ ║                               ║
echo ║          ╚════╝     ╚═╝╚═╝                               ║
echo ║                                                           ║
echo ║        🎬 小红书视频下载助手 - 轻量级 API 服务          ║
echo ║                                                           ║
echo ╚═══════════════════════════════════════════════════════════╝
echo.
echo.

REM 检查Python
python --version >nul 2>&1
if errorlevel 1 (
    echo 错误: 未找到Python，请先安装Python 3.10+
    pause
    exit /b 1
)

REM 检查依赖
python -c "import fastapi" >nul 2>&1
if errorlevel 1 (
    echo 正在安装依赖...
    pip install -r requirements.txt -q
)

REM 启动服务
echo.
echo 🚀 启动服务中...
echo.
echo 📚 API文档地址:
echo    - Swagger UI: http://127.0.0.1:5556/docs
echo    - ReDoc:      http://127.0.0.1:5556/redoc
echo.
echo ⚠️  停止服务: Ctrl+C
echo.
echo ======================================
echo.

python run_waitress.py

pause
