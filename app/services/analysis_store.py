"""AI 분석 결과를 조회 가능한 구조로 저장 (AI 고도화 대응, 2026-12-07).

AI 응답 본문은 scan_images.ai_response / merge_results.ai_response에 그대로 남기고, 여기서는 검출 객체·통합 도서·
식별 후보·버전·처리 시간을 꺼내 테이블에 넣는다. 필드 이름은 AI와 협의 중인 [가정]이며, 없거나 형식이 다르면
비워 두고 원본(raw)만 남긴다 (특정 모델·점수 산식에 묶이지 않게).

[가정] 책 항목(result.books[] / tracks[])에서 읽는 필드
  anchor_id, order, bbox, normalized_bbox, extracted_candidates (OCR 관측 정보),
  identification_status, identification_score, identification_verified, place_check_eligible, order_check_eligible,
  verified_classification, verified_call_number, book_id_candidate, book_copy_id, holding_confirmed,
  candidates[] 또는 top10[]: {book_id, book_copy_id | registration_candidate, call_number, title, score,
                              evidence | features}
"""
from typing import Any

from sqlalchemy.orm import Session

from app.models import BookTrack, DetectedBook, IdentificationCandidate, MergeResult, ScanImage

MAX_CANDIDATES = 50   # 후보 목록 상한 (AI가 Top-N을 바꿔도 되도록 넉넉하게)


def _text(value, limit: int) -> str | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _bool(value) -> bool | None:
    return value if isinstance(value, bool) else None


def bib_id(value) -> int | None:
    """AI book_id_candidate / book_id (= 우리 books.id, 숫자)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and value.strip().isdigit() else None


def _box(value) -> list[float] | None:
    if isinstance(value, list) and len(value) == 4 and all(_num(v) is not None for v in value):
        return [float(v) for v in value]
    return None


def identification_fields(item: dict) -> dict[str, Any]:
    """검출 객체·통합 도서 공통 식별 필드."""
    return {
        "identification_status": _text(item.get("identification_status"), 32),
        "identification_score": _num(item.get("identification_score")),
        "identification_verified": _bool(item.get("identification_verified")),
        "place_check_eligible": _bool(item.get("place_check_eligible")),
        "order_check_eligible": _bool(item.get("order_check_eligible")),
        "verified_classification": _text(item.get("verified_classification"), 64),
        "verified_call_number": _text(item.get("verified_call_number"), 200),
        "book_id_candidate": bib_id(item.get("book_id_candidate")),
        "book_copy_id": _text(item.get("book_copy_id"), 32),
        "holding_confirmed": _bool(item.get("holding_confirmed")),
    }


def candidates_of(item: dict) -> list[IdentificationCandidate]:
    """후보 목록 (candidates[] 우선, 없으면 top10[]). 순서 그대로 rank 1부터."""
    found = item.get("candidates") if isinstance(item.get("candidates"), list) else item.get("top10")
    rows = []
    for rank, c in enumerate([c for c in found or [] if isinstance(c, dict)][:MAX_CANDIDATES], start=1):
        evidence = c.get("evidence") if isinstance(c.get("evidence"), dict) else c.get("features")
        rows.append(IdentificationCandidate(
            rank=rank, book_id=bib_id(c.get("book_id")),
            book_copy_id=_text(c.get("book_copy_id") or c.get("registration_candidate"), 32),
            call_number=_text(c.get("call_number"), 200), title=_text(c.get("title"), 500),
            score=_num(c.get("score")), evidence=evidence if isinstance(evidence, dict) else None, raw=c))
    return rows


def versions_of(body: dict) -> dict[str, Any] | None:
    """AI 분석 버전들 (pipeline_version, detection_version, …, identification_version). 최상위와 result 안에서 찾는다."""
    found: dict[str, Any] = {}
    for holder in (body.get("result"), body):
        if isinstance(holder, dict):
            for key, value in holder.items():
                if (key.endswith("_version") or key == "version") and isinstance(value, (str, int, float)):
                    found.setdefault(key, value)
            if isinstance(holder.get("versions"), dict):
                for key, value in holder["versions"].items():
                    found.setdefault(key, value)
    return found or None


def timings_of(body: dict) -> dict[str, Any] | None:
    """단계별 처리 시간 (result.timings 또는 최상위 timings)."""
    for holder in (body.get("result"), body):
        if isinstance(holder, dict) and isinstance(holder.get("timings"), dict):
            return holder["timings"]
    return None


def store_detected_books(db: Session, image: ScanImage, books: list, observation_ids: dict[int, str]) -> None:
    """사진의 검출 객체를 저장한다 (최초 촬영·재촬영 모두, 식별 실패도). observation_ids: id(책 dict) → 관측 ID."""
    seen_anchors: set[str] = set()
    for item in books:
        if not isinstance(item, dict):
            continue
        anchor = _text(item.get("anchor_id"), 64)
        if anchor in seen_anchors:   # 같은 사진에 같은 anchor가 두 번 오면 첫 번째만 (원본은 ai_response에 그대로)
            continue
        if anchor:
            seen_anchors.add(anchor)
        order = item.get("order")
        extracted = item.get("extracted_candidates")
        row = DetectedBook(
            scan_image_id=image.id, scan_session_id=image.scan_session_id, slot_id=image.slot_id,
            capture_round=image.capture_round, anchor_id=anchor,
            order=order if isinstance(order, int) and not isinstance(order, bool) and order >= 1 else None,
            bbox=_box(item.get("bbox")), normalized_bbox=_box(item.get("normalized_bbox")),
            observation_id=observation_ids.get(id(item)),
            ocr_observed=extracted if isinstance(extracted, dict) else None, raw=item,
            **identification_fields(item))
        row.candidates = candidates_of(item)
        db.add(row)


def anchors_of(item: dict) -> list[dict[str, str]]:
    """통합 도서가 보인 곳 [{image_id, anchor_id}]. [가정] anchors[] (또는 observations[])."""
    found = item.get("anchors") if isinstance(item.get("anchors"), list) else item.get("observations")
    return [{"image_id": str(a["image_id"]), "anchor_id": str(a["anchor_id"])}
            for a in found or [] if isinstance(a, dict) and a.get("image_id") and a.get("anchor_id")]


def store_tracks(db: Session, merge: MergeResult, tracks: list) -> int:
    """통합 결과의 세션 안 도서 객체를 저장한다. 저장한 수."""
    count = 0
    seen: set[str] = set()
    for i, item in enumerate(t for t in tracks if isinstance(t, dict)):
        track_id = _text(item.get("book_track_id"), 64) or f"T{i + 1:03d}"
        if track_id in seen:
            continue
        seen.add(track_id)
        order = item.get("order")
        row = BookTrack(
            merge_result_id=merge.id, scan_session_id=merge.scan_session_id, slot_id=merge.slot_id,
            book_track_id=track_id,
            order=order if isinstance(order, int) and not isinstance(order, bool) and order >= 1 else None,
            anchors=anchors_of(item), raw=item, **identification_fields(item))
        row.candidates = candidates_of(item)
        db.add(row)
        count += 1
    return count
