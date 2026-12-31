"""数据模型定义 - 基于XHS-Downloader架构"""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class ExtractParams(BaseModel):
    """单个作品提取参数模型"""

    url: str = Field(..., min_length=1, description="小红书作品链接/分享文本（建议携带 xsec_token）")
    download: bool = Field(False, description="是否下载文件")
    index: Optional[List[int | str]] = Field(None, description="指定下载的图片序号，支持 [1,2] 或 ['1-3']")
    cookie: Optional[str] = Field(None, description="自定义 Cookie（可选，不传则使用 Cookie 池）")
    proxy: Optional[str] = Field(None, description="代理地址（可选）")
    skip: bool = Field(False, description="跳过本地已存在的文件")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "url": "https://www.xiaohongshu.com/explore/xxxxxxxxxxxxxxxxxxxxxxxx?xsec_token=xxx&xsec_source=pc_share",
                "download": False,
                "index": [1, 2, 3],
                "cookie": None,
                "proxy": None,
                "skip": False,
            }
        }
    )


class BatchExtractParams(BaseModel):
    """批量提取参数模型（请求体 JSON）"""

    urls: List[str] = Field(..., min_length=1, description="小红书作品链接列表")
    download: bool = Field(False, description="是否下载文件")
    index: Optional[List[int | str]] = Field(None, description="指定下载的图片序号")
    cookie: Optional[str] = Field(None, description="自定义 Cookie（可选）")
    proxy: Optional[str] = Field(None, description="代理地址（可选）")
    skip: bool = Field(False, description="跳过本地已存在的文件")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "urls": [
                    "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaaaaaaaaaa?xsec_token=aaa",
                    "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbbbbbbbbbb?xsec_token=bbb",
                ],
                "download": False,
                "skip": False,
            }
        }
    )


class WorkData(BaseModel):
    """作品数据模型"""

    作品ID: str = Field(..., description="作品唯一标识")
    作品链接: str = Field(..., description="作品网页链接")
    作品标题: Optional[str] = Field(None, description="作品标题")
    作品描述: Optional[str] = Field(None, description="作品描述")
    作品类型: str = Field(..., description="作品类型: 视频/图文/图集")
    作品标签: Optional[List[str]] = Field(None, description="作品标签列表")
    发布时间: str = Field(..., description="发布时间")
    点赞数量: str = Field("0", description="点赞数")
    评论数量: str = Field("0", description="评论数")
    分享数量: str = Field("0", description="分享数")
    收藏数量: str = Field("0", description="收藏数")
    作者昵称: str = Field(..., description="作者昵称")
    作者ID: str = Field(..., description="作者ID")
    作者链接: Optional[str] = Field(None, description="作者个人页链接")
    下载地址: Optional[List[str]] = Field(None, description="下载链接列表")
    图片地址: Optional[List[str]] = Field(None, description="图片地址列表")
    动图地址: Optional[List[Optional[str]]] = Field(None, description="livPhoto动图链接")


class ExtractData(BaseModel):
    """提取响应数据模型"""

    message: str = Field(..., description="响应消息")
    params: ExtractParams = Field(..., description="请求参数（Cookie 已脱敏）")
    data: Optional[Dict[str, Any] | List[Dict[str, Any]]] = Field(None, description="作品数据")
    success: bool = Field(True, description="是否成功")
    error_code: Optional[str] = Field(None, description="失败时的错误码")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "message": "获取小红书作品数据成功",
                "params": {
                    "url": "https://www.xiaohongshu.com/explore/xxx?xsec_token=xxx",
                    "download": False,
                    "index": None,
                    "cookie": None,
                    "proxy": None,
                    "skip": False,
                },
                "data": {
                    "作品ID": "xxx",
                    "作品标题": "示例",
                    "作品类型": "视频",
                    "下载地址": ["url1"],
                },
                "success": True,
                "error_code": None,
            }
        }
    )


class HealthResponse(BaseModel):
    """健康检查响应"""

    status: str = Field(..., description="服务状态")
    version: str = Field(..., description="API版本")
    timestamp: str = Field(..., description="当前时间戳")
    cookies: Dict[str, int] = Field(default_factory=dict, description="Cookie 池状态统计")


class CookieImportParams(BaseModel):
    """导入 Cookie 参数"""

    cookie: str = Field(..., min_length=1, description="浏览器中复制的完整 Cookie 字符串")
    source: str = Field("api", description="来源标记")
    verify: bool = Field(True, description="导入后是否立即校验登录状态")


class CookieRefreshParams(BaseModel):
    """刷新 Cookie 池参数"""

    refresh_browser: bool = Field(True, description="是否同时从浏览器登录配置刷新 Cookie")


class ErrorResponse(BaseModel):
    """错误响应"""

    code: int = Field(..., description="错误代码")
    message: str = Field(..., description="错误消息")
    detail: Optional[str] = Field(None, description="错误详情")
