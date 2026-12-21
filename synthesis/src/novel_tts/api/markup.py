"""内联情绪标记：规范查询、导出与文本分析接口。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from ..config import settings
from ..frontend import markup as markup_frontend

router = APIRouter(tags=["markup"])


class AnnotateRequest(BaseModel):
    text: str = Field(description="原始文本或已带内联标记的文本")
    auto_markup: bool = Field(
        default=True,
        description="true：自动分析双引号对白；false：只读取文本中已有的标记",
    )
    previous: str = Field(default="", description="可选：首句之前的上下文")
    next: str = Field(default="", description="可选：末句之后的上下文")


def _markdown_response(download: bool = False) -> Response:
    body = markup_frontend.markup_spec_markdown()
    disposition = "attachment" if download else "inline"
    return Response(
        content=body,
        media_type="text/markdown; charset=utf-8",
        headers={
            "content-disposition": f'{disposition}; filename="inline-emotion-markup.md"',
            "cache-control": "no-store",
        },
    )


@router.get("/api/v1/tts/markup/spec")
def markup_spec(
    format: str = Query(default="json", pattern="^(json|md)$"),
    download: bool = False,
) -> Any:
    """查询内联标记规范；``format=md`` 可直接保存为 .md 文件。"""
    if format == "md":
        return _markdown_response(download=download)
    data = markup_frontend.markup_spec_data()
    data["markdown"] = markup_frontend.markup_spec_markdown()
    return data


@router.get("/api/v1/tts/markup/spec.md")
def markup_spec_md(download: bool = False) -> Response:
    return _markdown_response(download=download)


@router.post("/api/v1/tts/markup/spec/export")
def export_markup_spec() -> dict:
    """把当前规范写回项目 ``docs/内联情绪标记规范.md``。"""
    try:
        target = markup_frontend.write_markup_spec_markdown()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写入规范失败: {exc}") from exc
    return {
        "status": "written",
        "path": str(target),
        "relative_path": markup_frontend.DOC_RELATIVE_PATH,
        "endpoint": "/api/v1/tts/markup/spec?format=md",
        "download_endpoint": "/api/v1/tts/markup/spec.md?download=true",
        "bytes": target.stat().st_size,
        "version": markup_frontend.MARKUP_VERSION,
    }


@router.post("/api/v1/tts/markup/annotate")
def annotate(req: AnnotateRequest) -> dict:
    """分析双引号对白并返回标记后文本、纯文本与逐句分析。"""
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text 不能为空")
    if len(text) > settings.max_chars:
        raise HTTPException(status_code=413, detail=f"文本超过 {settings.max_chars} 字，请分段请求")
    result = markup_frontend.annotate_inline_markup(
        text,
        auto=req.auto_markup,
        context_before=req.previous,
        context_after=req.next,
    )
    return result.to_dict()
