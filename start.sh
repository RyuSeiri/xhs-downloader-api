#!/bin/bash

clear

echo ""
echo "╔═══════════════════════════════════════════════════════════╗"
echo "║                                                           ║"
echo "║          ╔════╗     ╔═╗╔═╗                               ║"
echo "║          ║    ║     ║ ║║ ║  XHS Download API            ║"
echo "║          ║ λ  ║ λ λ ║ ║║ ║                               ║"
echo "║          ╚════╝     ╚═╝╚═╝                               ║"
echo "║                                                           ║"
echo "║        🎬 小红书视频下载助手 - 轻量级 API 服务          ║"
echo "║                                                           ║"
echo "╚═══════════════════════════════════════════════════════════╝"
echo ""

# 检查Python
if ! command -v python3 &> /dev/null; then
    echo "错误: 未找到Python3，请先安装Python 3.10+"
    exit 1
fi

# 检查依赖
python3 -c "import fastapi" &> /dev/null
if [ $? -ne 0 ]; then
    echo "正在安装依赖..."
    pip3 install -r requirements.txt -q
fi

# 启动服务
echo ""
echo "📚 API文档地址:"
echo "   - Swagger UI: http://127.0.0.1:5556/docs"
echo "   - ReDoc:      http://127.0.0.1:5556/redoc"
echo ""
echo "⚠️  停止服务: Ctrl+C"
echo ""

python3 run_waitress.py
