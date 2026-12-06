"""OCR 결과 → DB 매칭 테스트 (저장하지 않고 결과만 돌려준다).

실제 흐름(POST /scan-images/{id}/ocr-result)과 같은 조각 매칭(fragment_match)을 쓴다.
사진 1장의 책들을 왼쪽부터 한꺼번에 매칭하므로, 점수가 비슷한 후보는 앞뒤 책의 청구기호 순서로 고른다.

판정
- COPY_CONFIRMED: 매칭기가 복본(등록번호)까지 확정
- BOOK_CONFIRMED: 복본은 못 정했지만 1등 도서가 MIN_CONFIRM 이상이고, 다른 도서 후보보다 MIN_MARGIN 이상 높음
                  (복본 기호 c.N을 못 읽어 같은 책 복본끼리 점수가 같은 경우)
- UNCONFIRMED: 후보는 있지만 도서를 하나로 정할 수 없음
- NOT_FOUND: 후보 없음
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Book, BookCopy
from app.schemas.ocr_match import MatchCandidate, MatchStatus, OcrGroupMatch, OcrMatchRequest, OcrMatchResponse
from app.services.catalog_match import MatchResult
from app.services.fragment_match import MIN_CONFIRM, MIN_MARGIN, get_fragment_index, match_image

MAX_SHOWN = 5


def match_ocr(db: Session, request: OcrMatchRequest) -> OcrMatchResponse:
    groups = sorted(request.groups, key=lambda g: g.order)
    texts = [[i.text.strip() for i in g.items if i.text.strip()] for g in groups]
    results = match_image(get_fragment_index(db), texts)

    copy_ids = {c for r in results for c, _ in r.candidates} | {r.book_copy_id for r in results}
    copy_ids.discard(None)
    info = {row.id: row for row in db.execute(
        select(BookCopy.id, BookCopy.book_id, BookCopy.call_number, Book.title)
        .join(Book, Book.id == BookCopy.book_id).where(BookCopy.id.in_(copy_ids)))} if copy_ids else {}

    out = []
    for group, ocr_texts, result in zip(groups, texts, results):
        candidates = [MatchCandidate(book_id=info[c].book_id, book_copy_id=c, title=info[c].title,
                                     call_number=info[c].call_number, score=s)
                      for c, s in result.candidates[:MAX_SHOWN] if c in info]
        status, book_id, copy_id = _judge(result, info)
        top = info.get(copy_id or (result.candidates[0][0] if result.candidates else None))
        decided = status in (MatchStatus.COPY_CONFIRMED, MatchStatus.BOOK_CONFIRMED)
        out.append(OcrGroupMatch(
            order=group.order, bbox=group.bbox, uncertain=group.uncertain,
            uncertain_reasons=group.uncertain_reasons, ocr_texts=ocr_texts, match_status=status,
            match_score=result.score if copy_id else (result.candidates[0][1] if result.candidates else 0.0),
            book_id=book_id, book_copy_id=copy_id,
            matched_title=top.title if decided and top else None,
            matched_call_number=top.call_number if decided and top else None,
            candidates=candidates))
    return OcrMatchResponse(image_ref=request.image_ref, book_count=len(out), results=out)


def _judge(result: MatchResult, info: dict) -> tuple[MatchStatus, int | None, str | None]:
    if result.book_copy_id and result.book_copy_id in info:
        return MatchStatus.COPY_CONFIRMED, info[result.book_copy_id].book_id, result.book_copy_id
    scored = [(info[c].book_id, s) for c, s in result.candidates if c in info]
    if not scored:
        return MatchStatus.NOT_FOUND, None, None
    best_book, best = scored[0]
    other = max((s for b, s in scored if b != best_book), default=0.0)
    if best >= MIN_CONFIRM and best - other >= MIN_MARGIN:
        return MatchStatus.BOOK_CONFIRMED, best_book, None
    return MatchStatus.UNCONFIRMED, None, None
