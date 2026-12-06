"""OCR 결과 → DB 매칭 테스트 API (AI 담당자용)."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.enums import DeviceType
from app.core.security import require_device
from app.db.session import get_db
from app.schemas.ocr_match import OcrMatchRequest, OcrMatchResponse
from app.services.ocr_match import match_ocr

router = APIRouter(tags=["ocr-match"])


@router.post("/ocr/match", response_model=OcrMatchResponse, dependencies=[Depends(require_device(DeviceType.AI))])
def ocr_match(request: OcrMatchRequest, db: Session = Depends(get_db)):
    """사진 1장의 책별 OCR 결과를 도서관 장서(DB)와 매칭해 본다 (AI API 키 필요). DB에는 저장하지 않는다.

    order마다 OCR 원문(ocr_texts)과 매칭 결과(도서 ID, 매칭 상태, 점수, 복본이 확정되면 등록번호)를 돌려준다.
    """
    return match_ocr(db, request)
