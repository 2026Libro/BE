"""AI 분석 결과 조회·통합·재촬영 요청 상태 API (AI 고도화 대응, 2026-12-07, 필드 이름은 [가정]).

검출 객체   GET  /scan-images/{image_id}/detected-books          사진 1장의 검출 책 (식별 실패 포함) + 후보·근거
통합 결과   POST /scan-sessions/{id}/slots/{slot}/merge           관리자: BE가 AI 통합 분석(/ocr/merge) 호출 (202)
            POST /scan-sessions/{id}/slots/{slot}/merge-result    AI: 통합 결과를 직접 보냄 (AI 키)
            GET  /scan-sessions/{id}/slots/{slot}/merge-results   통합 이력 (최신 순, is_current = 현재 결과)
            GET  /merge-results/{merge_id}                         통합 결과 + 세션 안 도서 객체(tracks) + 후보
재촬영 요청 GET  /scan-sessions/{id}/rescan-requests              요청별 처리 상태 (HW가 다음 촬영 대상을 고를 때)
            GET  /rescan-requests/{id}                             상태 + 이력
            POST /rescan-requests/{id}/status                      HW·관리자: DISPATCHED / SKIPPED / FAILED
"""
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.config import Settings, get_settings
from app.core.enums import DeviceType, RescanRequestStatus
from app.core.errors import AppError
from app.core.ids import SLOT_ID_PATTERN
from app.core.security import require_admin, require_admin_or_robot, require_device
from app.db.session import get_db, get_session_factory
from app.models import DetectedBook, ScanSession
from app.schemas.analysis import (
    DetectedBookRead,
    MergeResultDetail,
    MergeResultRead,
    RescanRequestRead,
    RescanStatusIn,
)
from app.schemas.common import ErrorCode
from app.services import merge as merge_service
from app.services import rescan_request as rescan_service
from app.services.scan_image import get_image
from app.services.scan_session import get_session

router = APIRouter(tags=["analysis"])


@router.get("/scan-images/{image_id}/detected-books", response_model=list[DetectedBookRead])
def list_detected_books(image_id: str, db: Session = Depends(get_db)):
    """사진 1장에서 AI가 검출한 책 객체 (최초 촬영·재촬영 모두, DB 식별 실패 포함). 순번 순."""
    get_image(db, image_id)
    return list(db.scalars(select(DetectedBook).where(DetectedBook.scan_image_id == image_id)
                           .options(selectinload(DetectedBook.candidates))
                           .order_by(DetectedBook.order.is_(None), DetectedBook.order, DetectedBook.id)))


@router.post("/scan-sessions/{session_id}/slots/{slot_id}/merge", response_model=MergeResultRead,
             status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_admin)])
def request_merge(session_id: str, slot_id: str, background: BackgroundTasks,
                  db: Session = Depends(get_db), settings: Settings = Depends(get_settings),
                  session_factory=Depends(get_session_factory)):
    """BE가 AI 통합 분석(AI_MERGE_URL)을 부른다. 이 칸의 분석 완료 사진(최초 촬영 + 재촬영)을 모두 보낸다.

    재촬영 사진 분석이 끝나면 자동으로도 부른다 (AI_MERGE_URL이 있을 때). 진행 중이면 409.
    """
    merge = merge_service.start_merge(db, session_id, slot_id, settings)
    background.add_task(merge_service.run_merge, session_factory, merge.id, settings)
    return merge


@router.post("/scan-sessions/{session_id}/slots/{slot_id}/merge-result", response_model=MergeResultRead,
             dependencies=[Depends(require_device(DeviceType.AI))])
def submit_merge_result(session_id: str, slot_id: str, body: dict[str, Any] = Body(
        description="AI 통합 결과 그대로: {tracks: [{book_track_id, order, anchors: [{image_id, anchor_id}], …}], "
                    "request_results: [...], rescan: {...}, source_image_ids: [...]}. 실패는 {status: FAILED, error}"),
        db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    """AI가 통합 결과를 직접 보낸다 (AI 키). 새 통합 결과로 저장하고 현재 결과로 바꾼다 (이전 결과는 이력으로 남음)."""
    return merge_service.receive_merge_result(db, session_id, slot_id, body, settings)


@router.get("/scan-sessions/{session_id}/slots/{slot_id}/merge-results", response_model=list[MergeResultRead])
def list_merge_results(session_id: str, slot_id: str, db: Session = Depends(get_db)):
    get_session(db, session_id)
    return merge_service.list_merges(db, session_id, slot_id)


@router.get("/merge-results/{merge_id}", response_model=MergeResultDetail)
def get_merge_result(merge_id: str, db: Session = Depends(get_db)):
    return merge_service.get_merge(db, merge_id)


@router.get("/scan-sessions/{session_id}/rescan-requests", response_model=list[RescanRequestRead])
def list_rescan_requests(session_id: str, slot_id: str | None = Query(default=None, pattern=SLOT_ID_PATTERN),
                         status_: RescanRequestStatus | None = Query(default=None, alias="status"),
                         db: Session = Depends(get_db)):
    """재촬영 요청별 처리 상태. HW는 status=REQUESTED(또는 DISPATCHED)인 요청을 찍고,
    업로드할 때 parent_image_id=source_image_id, rescan_request_id=request_id로 보낸다."""
    get_session(db, session_id)
    return rescan_service.list_requests(db, session_id, slot_id, status_)


@router.get("/rescan-requests/{request_pk}", response_model=RescanRequestRead)
def get_rescan_request(request_pk: int, db: Session = Depends(get_db)):
    return rescan_service.get_request(db, request_pk)


@router.post("/rescan-requests/{request_pk}/status", response_model=RescanRequestRead)
def update_rescan_status(request_pk: int, data: RescanStatusIn, db: Session = Depends(get_db),
                         who: tuple[str, str] = Depends(require_admin_or_robot)):
    """HW(로봇 키)·관리자가 바꾸는 상태: DISPATCHED(로봇에 전달), SKIPPED(생략), FAILED(촬영 실패).
    나머지 상태는 사진 업로드·AI 분석·통합 결과에 따라 자동으로 바뀐다."""
    req = rescan_service.get_request(db, request_pk)
    kind, who_id = who
    if kind == "ROBOT" and db.get(ScanSession, req.scan_session_id).robot_id != who_id:
        raise AppError(ErrorCode.FORBIDDEN, "다른 로봇 세션의 재촬영 요청입니다.", status_code=403)
    return rescan_service.set_status(db, req, data.status, f"{kind}:{who_id}", data.note)
