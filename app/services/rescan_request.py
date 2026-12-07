"""재촬영 요청 상태·이력 관리 (AI 제안 2026-12-07).

재촬영 필요 여부·대상 영역·추가 촬영 종료는 AI가 판단하고, BE는 요청 1건의 처리 상태를 기록한다.

  REQUESTED → DISPATCHED → CAPTURED → ANALYZING → ANALYZED → MERGING → RESOLVED / UNRESOLVED
  FAILED: 촬영·통신·분석 실패 (재촬영 사진을 다시 올리거나 분석을 재시도하면 다시 진행)
  SKIPPED: 취소·생략
  UNRESOLVED: AI가 미해결로 판정, 또는 최대 추가 촬영 회차(MAX_RESCAN_ROUNDS, 최초 포함 총 3회)를 넘는 요청

자동으로 바뀌는 때
  - AI 분석·통합 결과에 rescan.requests가 옴 → REQUESTED (최대 회차를 넘는 요청은 UNRESOLVED)
  - 재촬영 사진 업로드(parent_image_id + rescan_request_id) → CAPTURED
  - 그 사진 AI 분석 시작 → ANALYZING, 완료 → ANALYZED, 실패 → FAILED
  - 통합 분석 시작 → MERGING, 통합 결과의 판정 → RESOLVED / UNRESOLVED (통합 실패면 ANALYZED로 되돌림)
HW·관리자가 바꾸는 때: DISPATCHED(로봇에 전달), SKIPPED(생략), FAILED(촬영 실패)
"""
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.config import Settings
from app.core.enums import RescanRequestStatus as S
from app.core.errors import AppError
from app.models import RescanRequest, RescanRequestEvent, ScanImage
from app.schemas.common import ErrorCode

log = logging.getLogger(__name__)

FINAL = {S.RESOLVED, S.UNRESOLVED, S.SKIPPED}
ALLOWED: dict[S, set[S]] = {
    S.REQUESTED: {S.DISPATCHED, S.CAPTURED, S.SKIPPED, S.FAILED},
    S.DISPATCHED: {S.CAPTURED, S.SKIPPED, S.FAILED},
    S.CAPTURED: {S.CAPTURED, S.ANALYZING, S.ANALYZED, S.FAILED, S.SKIPPED},
    S.ANALYZING: {S.ANALYZED, S.FAILED},
    S.ANALYZED: {S.CAPTURED, S.ANALYZING, S.MERGING, S.RESOLVED, S.UNRESOLVED, S.SKIPPED},
    S.MERGING: {S.RESOLVED, S.UNRESOLVED, S.ANALYZED, S.FAILED},
    S.FAILED: {S.CAPTURED, S.ANALYZING, S.SKIPPED},
    S.RESOLVED: set(), S.UNRESOLVED: set(), S.SKIPPED: set(),
}
MANUAL = {S.DISPATCHED, S.SKIPPED, S.FAILED}   # HW·관리자가 직접 바꿀 수 있는 상태


def _move(db: Session, req: RescanRequest, to: S, actor: str, note: str | None = None) -> None:
    db.add(RescanRequestEvent(rescan_request_pk=req.id, from_status=req.status, to_status=to, actor=actor,
                              note=note[:500] if note else None))
    req.status = to
    req.status_reason = note[:500] if note else None


def advance(db: Session, req: RescanRequest | None, to: S, note: str | None = None, actor: str = "SYSTEM") -> bool:
    """자동 상태 변경. 허용되지 않는 변경은 기록만 하고 무시한다 (흐름을 막지 않음). 바꿨으면 True."""
    if req is None:
        return False
    if to not in ALLOWED[req.status]:
        log.info("재촬영 요청 %s 상태 변경 무시: %s → %s", req.id, req.status, to)
        return False
    _move(db, req, to, actor, note)
    return True


def judge(db: Session, req: RescanRequest, to: S, note: str | None) -> bool:
    """AI 판정(RESOLVED / UNRESOLVED): 아직 끝나지 않은 요청이면 단계와 상관없이 반영한다
    (다른 사진·통합으로 촬영 전에 해결될 수도 있으므로). 바꿨으면 True."""
    if req.status in FINAL or to not in (S.RESOLVED, S.UNRESOLVED):
        return False
    _move(db, req, to, "AI", note)
    return True


def find(db: Session, source_image_id: str | None, request_id: str | None) -> RescanRequest | None:
    if not source_image_id or not request_id:
        return None
    return db.scalar(select(RescanRequest).where(RescanRequest.source_image_id == source_image_id,
                                                 RescanRequest.request_id == request_id))


def create_from(db: Session, rescan: dict | None, default_source: ScanImage | None, settings: Settings,
                merge_result_id: str | None = None) -> int:
    """AI rescan 객체의 requests[]로 재촬영 요청을 만든다 (이미 있으면 그대로). 만든 수.

    좌표 기준 사진: 요청의 source_image_id → rescan.source_image_id → default_source 순.
    """
    if not isinstance(rescan, dict):
        return 0
    made = 0
    for item in rescan.get("requests") or []:
        if not isinstance(item, dict) or not item.get("request_id"):
            continue
        source_id = item.get("source_image_id") or rescan.get("source_image_id") or (default_source.id if default_source else None)
        source = db.get(ScanImage, str(source_id)) if source_id else None
        if source is None:
            log.warning("재촬영 요청 %s: 기준 사진 %s가 없어 상태를 만들지 않음", item.get("request_id"), source_id)
            continue
        request_id = str(item["request_id"])[:64]
        if find(db, source.id, request_id):
            continue
        target_round = source.capture_round + 1
        req = RescanRequest(scan_session_id=source.scan_session_id, slot_id=source.slot_id, source_image_id=source.id,
                            merge_result_id=merge_result_id, request_id=request_id, target_round=target_round,
                            status=S.REQUESTED, raw=item)
        db.add(req)
        db.flush()
        db.add(RescanRequestEvent(rescan_request_pk=req.id, from_status=None, to_status=S.REQUESTED, actor="AI"))
        if target_round > 1 + settings.max_rescan_rounds:
            # 최초 촬영 포함 3회까지 찍고도 해결 못 함 → 미해결로 남김 (AI 합의 2026-12-07)
            _move(db, req, S.UNRESOLVED, "SYSTEM", f"최대 추가 촬영 {settings.max_rescan_rounds}회를 넘어 미해결")
        made += 1
    return made


def of_image(db: Session, image: ScanImage) -> RescanRequest | None:
    """재촬영 사진이 응답하는 요청."""
    return find(db, image.parent_image_id, image.rescan_request_id)


def list_requests(db: Session, session_id: str, slot_id: str | None = None,
                  status: S | None = None) -> list[RescanRequest]:
    stmt = (select(RescanRequest).where(RescanRequest.scan_session_id == session_id)
            .options(selectinload(RescanRequest.events)).order_by(RescanRequest.id))
    if slot_id:
        stmt = stmt.where(RescanRequest.slot_id == slot_id)
    if status:
        stmt = stmt.where(RescanRequest.status == status)
    return list(db.scalars(stmt))


def get_request(db: Session, pk: int) -> RescanRequest:
    req = db.get(RescanRequest, pk)
    if req is None:
        raise AppError(ErrorCode.NOT_FOUND, f"재촬영 요청 {pk}를 찾을 수 없습니다.", status_code=404)
    return req


def set_status(db: Session, req: RescanRequest, to: S, actor: str, note: str | None) -> RescanRequest:
    """HW·관리자가 상태를 바꿀 때 (DISPATCHED / SKIPPED / FAILED). 같은 상태로 다시 보내면 그대로 돌려준다."""
    if to not in MANUAL:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"직접 바꿀 수 있는 상태는 {sorted(MANUAL)}입니다.", status_code=422,
                       details=[{"field": "status", "message": str(to)}])
    if req.status is to:
        return req
    if to not in ALLOWED[req.status]:
        raise AppError(ErrorCode.INVALID_STATE, f"{req.status} 상태에서 {to}(으)로 바꿀 수 없습니다.", status_code=409)
    _move(db, req, to, actor, note)
    db.commit()
    return req
