"""API 请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from . import config


class SubmitRequest(BaseModel):
    btih: list[str] = Field(min_length=1)
    wp_path_id: str = ""


class PreviewRequest(BaseModel):
    btih: list[str] = Field(min_length=1)


class ExportSelectedRequest(BaseModel):
    btih: list[str] = Field(min_length=1)


class SharePreviewRequest(BaseModel):
    per_share: int = config.SHARE_BATCH


class ShareRequest(BaseModel):
    receive_code: str = ""
    per_share: int = config.SHARE_BATCH


class ShareSinglePreviewRequest(BaseModel):
    btih: list[str] = Field(min_length=1)


class ShareSingleRequest(BaseModel):
    btih: list[str] = Field(min_length=1)
    receive_code: str = ""


class ShareRebuildPreviewRequest(BaseModel):
    share_code: str = ""  # 留空 = 全部含隐藏文件的分享


class ShareRebuildRequest(BaseModel):
    share_code: str = ""  # 留空 = 全部含隐藏文件的分享
    receive_code: str = ""


class ShareMarkClaimedRequest(BaseModel):
    share_codes: list[str] = Field(default_factory=list)
    all_claimable: bool = False
