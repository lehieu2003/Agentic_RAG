"""Connector routes: declare document sources, trigger syncs, read job status."""

from typing import Annotated, List
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from src.api.dependencies import get_connector_service
from src.application.connector_service import ConnectorService
from src.models import ConnectorCreate, ConnectorOut, ConnectorUpdate, SyncJob, SyncJobList

router = APIRouter(tags=["Nguồn dữ liệu (Connectors)"])
Service = Annotated[ConnectorService, Depends(get_connector_service)]


@router.post("/connectors", response_model=ConnectorOut, status_code=status.HTTP_201_CREATED,
             summary="Khai báo một nguồn dữ liệu (folder, S3/MinIO, web)")
def create_connector(payload: ConnectorCreate, service: Service) -> ConnectorOut:
    """Kiểm tra cấu hình bằng cách liệt kê nguồn một lần; trả về số item tìm thấy."""
    return service.create(payload)


@router.get("/connectors", response_model=List[ConnectorOut], summary="Danh sách nguồn dữ liệu và job gần nhất")
def list_connectors(service: Service) -> List[ConnectorOut]:
    return service.list()


@router.patch("/connectors/{connector_id}", response_model=ConnectorOut, summary="Bật/tắt, đổi lịch hoặc tuỳ chọn")
def update_connector(connector_id: int, patch: ConnectorUpdate, service: Service) -> ConnectorOut:
    """Các trường xác định nguồn (path, bucket, prefix, endpoint, sitemap/urls) không đổi được."""
    return service.update(connector_id, patch)


@router.delete("/connectors/{connector_id}", response_model=SyncJob, status_code=status.HTTP_202_ACCEPTED,
               summary="Xoá nguồn và toàn bộ tài liệu của nó (worker thực hiện)")
def delete_connector(connector_id: int, service: Service) -> SyncJob:
    return service.delete(connector_id)


@router.post("/connectors/{connector_id}/sync", response_model=SyncJob, status_code=status.HTTP_202_ACCEPTED,
             summary="Sync ngay (thử lại cả các item lỗi)")
def sync_connector(connector_id: int, service: Service) -> SyncJob:
    return service.sync_now(connector_id)


@router.get("/connectors/{connector_id}/jobs", response_model=SyncJobList, summary="Lịch sử job của một nguồn")
def connector_jobs(
    connector_id: int, service: Service,
    limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0),
) -> SyncJobList:
    return service.jobs(connector_id, limit, offset)


@router.get("/sync-jobs/{job_id}", response_model=SyncJob, summary="Trạng thái và số liệu của một job")
def sync_job(job_id: UUID, service: Service) -> SyncJob:
    return service.job(job_id)
