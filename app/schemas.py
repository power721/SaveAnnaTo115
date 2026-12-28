"""API 请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class SubmitRequest(BaseModel):
    btih: list[str] = Field(min_length=1)
    wp_path_id: str = ""


class PreviewRequest(BaseModel):
    btih: list[str] = Field(min_length=1)


class ExportSelectedRequest(BaseModel):
    btih: list[str] = Field(min_length=1)


class SharePreviewRequest(BaseModel):
    wp_path_id: str = ""
    per_share: int = 100


class ShareRequest(BaseModel):
    wp_path_id: str = ""
    receive_code: str = ""
    per_share: int = 100
