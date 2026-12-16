"""Data-lineage routes: answer -> chunks -> document version -> source, and back."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from src.api.dependencies import get_lineage_service
from src.application.lineage_service import LineageService
from src.models import MessageLineage, VersionUsagesResponse

router = APIRouter()


@router.get(
    "/messages/{message_id}/lineage",
    response_model=MessageLineage,
    tags=["Lineage"],
    summary="Truy vết câu trả lời: chunk đã dùng → phiên bản tài liệu → nguồn gốc",
)
def message_lineage(
    message_id: str,
    lineage: Annotated[LineageService, Depends(get_lineage_service)],
) -> MessageLineage:
    """Các chunk (theo thứ hạng) mà câu trả lời đã dùng, kèm phiên bản, hash, chất lượng nạp và file gốc."""
    return lineage.message_lineage(message_id)


@router.get(
    "/documents/{doc_name}/versions/{version}/usages",
    response_model=VersionUsagesResponse,
    tags=["Lineage"],
    summary="Những câu trả lời đã dùng một phiên bản tài liệu (phân tích ảnh hưởng)",
)
def version_usages(
    doc_name: str,
    version: int,
    lineage: Annotated[LineageService, Depends(get_lineage_service)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> VersionUsagesResponse:
    """Dùng khi phát hiện một phiên bản tài liệu sai: liệt kê các câu trả lời bị ảnh hưởng."""
    return lineage.version_usages(doc_name, version, limit, offset)
