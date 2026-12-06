"""서가 청구기호 흐름 검사 — '엉뚱한 책'과 '순서 오류' 찾기.

정확한 칸 위치(범위표)가 없어도, 도서관은 청구기호 순으로 책을 꽂으므로 흐름에서 튀는 책을 찾을 수 있다.

1. 서가 한 줄 만들기: 칸 순서(A-01-01 → 02 …) → 칸 안 사진 순서(촬영 시각) → 사진 안 왼쪽부터 순번(order).
   [가정] 칸 번호 순서 = 책이 이어지는 순서. 한 칸에 사진이 여러 장이면 촬영 순서대로 왼쪽→오른쪽.
2. 가장 길게 순서가 맞는 책들(최장 비감소 부분수열)을 '제자리'로 본다. 나머지가 이탈.
3. 이탈한 책 중 제자리인 앞·뒤 책과 분류번호 앞 3자리(KDC 강목)가 모두 다르면 OUT_OF_PLACE(엉뚱한 책),
   같은 분류 근처면 OUT_OF_ORDER(순서만 어긋남).
4. 비교 청구기호: 식별된 복본의 청구기호. 복본 미확정이면 1등 후보 책의 청구기호(c.N 뗀 값)를 쓰되,
   다른 책 후보와 점수 차가 CANDIDATE_MARGIN 미만이면 UNIDENTIFIED로 두고 흐름 계산에서 뺀다.
5. 재관측으로 대체된 관측은 빼고 최신 관측만 쓴다. image_ref·order가 없는 관측은 위치를 몰라 제외.
   못 정한 책은 1등과 점수 차가 작은 후보 중 앞뒤 책 사이에 들어가는 후보로 추정한다 (inferred=true).
6. 한 칸을 여러 장으로 겹쳐 찍어 다음 사진 앞부분에 같은 책이 다시 나오면 DUPLICATE로 두고 흐름 계산에서 뺀다.
7. AI 불확실 표시(uncertain_reasons)는 이유별로 다룬다 (AI 담당자와 합의, 2026-12-01).
   - low_ocr_confidence: 복본이 확정됐거나, 1등 후보 점수가 STRONG_EVIDENCE 이상이면서 다른 책 후보와
     CANDIDATE_MARGIN 이상 차이 날 때만 판단. 아니면 UNIDENTIFIED
     (앞뒤 책으로 추정하지도 않는다).
   - no_title_text, incomplete_call_number 등: 매칭 결과대로 판단 (근거가 약하면 원래 규칙대로 UNIDENTIFIED).
   UNIDENTIFIED에는 이유(unidentified_reason)를 붙여 재관측 대상을 고를 수 있게 한다.
8. 복본을 확정하지 못한 책(같은 책 복본 여러 권)은 c.N을 뗀 청구기호로 책 단위 판단만 하고, book_copy_id는 null로 둔다.
   흐름 비교에서도 복본 기호는 보지 않는다 (c.2가 c.1보다 앞에 있어도 정상).

9. AI 정식 결과(result.books)의 관측은 책마다 검사 범위(check_scope)가 있다 (팀 합의 2026-12-06, 시연용).
   - 엉뚱한 책: ORDER·PLACE 책을 분류번호(첫 숫자 토큰)만으로 흐름 검사 → 이탈했고 앞뒤 책과 강목이 다르면 OUT_OF_PLACE.
     저자기호는 보지 않는다 (AI 식별 후보의 저자기호까지 믿을 근거가 부족).
   - 순서: 엉뚱한 책이 아닌 ORDER 책끼리만 전체 청구기호로 비교 → OUT_OF_ORDER. PLACE 책은 IN_PLACE (순서 미검사).
   - NONE 책: UNIDENTIFIED (NO_AI_CANDIDATE / LOW_IDENTIFICATION_SCORE / CLASSIFICATION_MISMATCH). 앞뒤 책으로 추정하지도 않는다.
   검사 범위가 있는 관측이 하나도 없으면(예전 AI 형식) 1~8의 예전 방식 그대로.

조회 API는 요청 때마다 계산한다. AI 분석 완료 시점에는 결과를 검증 결과(sequence_status)에 기록하고,
엉뚱한 책은 관리자 검토(REVIEW_REQUIRED)로 넘겨 알림(OUT_OF_PLACE)이 생긴다.
"""
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased, selectinload

from app.core.call_number import class_division, out_of_order, sort_key, split_prefix
from app.core.enums import CheckScope, ShelfOrderStatus, UnidentifiedReason, WorkflowStatus
from app.models import Book, BookCopy, Observation, ShelfSlot, VerificationResult
from app.schemas.verification import ShelfOrderCheck, SlotOrderBook, SlotOrderCheck, SlotOrderImage
from app.services.library_import import base_call_number
from app.services.scan_session import get_session

OUT_OF_PLACE_DIGITS = 3   # [가정] 분류번호 앞 몇 자리가 다르면 '엉뚱한 책'으로 볼지 (3 = KDC 강목)
CANDIDATE_MARGIN = 0.05   # [가정] 후보가 여러 책일 때 1등이 다른 책보다 이만큼 높으면 1등 책으로 흐름 판단
MAX_OVERLAP = 10          # [가정] 겹쳐 찍은 두 사진에서 겹칠 수 있는 최대 권수
NEIGHBOR_TIE = 0.06       # [가정] 못 정한 책에서 1등과 이만큼 차이 나는 후보까지 앞뒤 책 순서로 골라 본다
STRONG_EVIDENCE = 0.90    # [가정] AI가 low_ocr_confidence로 표시한 책을 그래도 판단할 1등 후보 최소 점수
LOW_OCR_CONFIDENCE = "low_ocr_confidence"


@dataclass
class _Entry:
    obs: Observation
    book: SlotOrderBook
    neighbors: list[str] = field(default_factory=list)
    held: bool = False        # 근거 부족으로 판단 보류 (앞뒤 책 추정도 하지 않음)


def _weak_evidence(obs: Observation, identified: str | None, copies: dict[str, BookCopy]) -> bool:
    """AI가 글자를 잘 못 읽었다고 표시했는데, 복본도 확정 못 했고
    1등 후보 점수가 STRONG_EVIDENCE 미만이거나 다른 책 후보와 점수 차가 CANDIDATE_MARGIN 미만인가."""
    if LOW_OCR_CONFIDENCE not in obs.uncertain_reasons or identified:
        return False
    ranked = sorted((c for c in obs.candidates if c.book_copy_id in copies), key=lambda c: (c.rank, c.book_copy_id))
    if not ranked or ranked[0].score < STRONG_EVIDENCE:
        return True
    top_book = copies[ranked[0].book_copy_id].book_id
    rival = next((c.score for c in ranked if copies[c.book_copy_id].book_id != top_book), None)
    return rival is not None and ranked[0].score - rival < CANDIDATE_MARGIN


def _latest_observations(db: Session, session_id: str) -> list[Observation]:
    newer = aliased(Observation)
    return list(db.scalars(
        select(Observation)
        .where(Observation.scan_session_id == session_id,
               Observation.image_ref.is_not(None), Observation.order.is_not(None),
               ~select(newer.id).where(newer.reobservation_of == Observation.id).exists())
        .options(selectinload(Observation.candidates))
    ))


def _reference(obs: Observation, identified: str | None, copies: dict[str, BookCopy]) -> tuple[str | None, str | None]:
    """(비교할 청구기호, 제목)"""
    if identified and (copy := copies.get(identified)) and copy.call_number:
        return copy.call_number, copy.book.title
    ranked = sorted((c for c in obs.candidates if c.book_copy_id in copies), key=lambda c: (c.rank, c.book_copy_id))
    if not ranked or not copies[ranked[0].book_copy_id].call_number:
        return None, None
    top = copies[ranked[0].book_copy_id]
    rival = next((c for c in ranked if copies[c.book_copy_id].book_id != top.book_id), None)
    # 후보가 모두 같은 책이거나, 1등 책이 다른 책보다 확실히 점수가 높으면 1등 책 기준으로 본다
    if rival is None or ranked[0].score - rival.score >= CANDIDATE_MARGIN:
        return base_call_number(top.call_number), top.book.title
    return None, None


def _infer_from_neighbors(entries: list[_Entry], copies: dict[str, BookCopy]) -> None:
    """후보가 여러 책이라 청구기호를 못 정한 책: 1등과 점수 차가 NEIGHBOR_TIE 이내인 후보 중
    앞·뒤 책(청구기호를 아는 가장 가까운 책) 사이에 들어가는 책을 고른다. inferred=True로 표시한다.

    맞는 후보가 없으면 UNIDENTIFIED 그대로 둔다. 흐름에 맞는 후보만 고르므로 엉뚱한 책을 숨기지 않는다
    (원래 판단할 수 없던 책을 '제자리일 가능성이 높음'으로 바꿀 뿐).
    고른 책이 다음 책의 앞 이웃이 되도록 왼쪽부터 한 권씩 정한다.
    """
    for i, e in enumerate(entries):
        if e.book.call_number or e.held or not e.obs.candidates:
            continue
        ranked = sorted((c for c in e.obs.candidates if c.book_copy_id in copies and copies[c.book_copy_id].call_number),
                        key=lambda c: (c.rank, c.book_copy_id))
        if not ranked:
            continue
        close = [c for c in ranked if ranked[0].score - c.score <= NEIGHBOR_TIE]
        before = next((x.book.call_number for x in reversed(entries[:i]) if x.book.call_number), None)
        after = next((x.book.call_number for x in entries[i + 1:] if x.book.call_number), None)
        if before is None and after is None:
            continue
        fits = []
        for c in close:
            call = base_call_number(copies[c.book_copy_id].call_number)
            if not ((before is None or sort_key(before) <= sort_key(call))
                    and (after is None or sort_key(call) <= sort_key(after))):
                continue
            # 이웃이 한쪽뿐이면 범위가 열려 있으므로, 그 이웃과 같은 분류(앞 3자리)인 후보만 인정한다
            only = before if after is None else after if before is None else None
            if only and class_division(only, OUT_OF_PLACE_DIGITS) != class_division(call, OUT_OF_PLACE_DIGITS):
                continue
            fits.append((c, call))
        if fits:
            # 점수가 높은 후보 → 같은 점수면 앞 책에 가장 가까운(청구기호가 가장 작은) 후보
            c, call = min(fits, key=lambda f: (-f[0].score, sort_key(f[1])))
            e.book.call_number, e.book.title, e.book.inferred = call, copies[c.book_copy_id].book.title, True
            e.book.status = ShelfOrderStatus.IN_ORDER


def _same_book(a: SlotOrderBook, b: SlotOrderBook) -> bool:
    """두 사진에서 본 책이 같은 책인가. 둘 다 복본을 확정했으면 복본으로, 아니면 청구기호(c.N 뗀 값)로 비교."""
    if a.book_copy_id and b.book_copy_id:
        return a.book_copy_id == b.book_copy_id
    return bool(a.call_number and b.call_number) and base_call_number(a.call_number) == base_call_number(b.call_number)


def _overlap(prev: list[_Entry], cur: list[_Entry]) -> int:
    """앞 사진 끝 k권과 다음 사진 앞 k권이 같은 책이면 k (가장 긴 것). 사진 가장자리의 식별 못 한 책은 건너뛰고 맞춘다."""
    a = [e for e in prev if e.book.call_number]
    b = [e for e in cur if e.book.call_number]
    for k in range(min(len(a), len(b), MAX_OVERLAP), 0, -1):
        if all(_same_book(x.book, y.book) for x, y in zip(a[-k:], b[:k])):
            return k
    return 0


def _mark_overlaps(entries: list[_Entry]) -> None:
    """한 칸을 여러 장으로 겹쳐 찍었을 때, 다음 사진에 다시 나온 책을 DUPLICATE로 표시한다 (entries는 서가 순서).

    겹친 구간 안의 식별 못 한 책(가장자리에 잘린 책)도 DUPLICATE로 본다.
    [가정] 같은 칸의 연속된 두 사진만 비교한다. 복본 기호를 못 읽은 같은 책 2권이 사진 경계에 딱 걸리면
    1권으로 합쳐질 수 있지만, 청구기호가 같아 흐름 판단에는 영향이 없다.
    """
    groups: list[list[_Entry]] = []
    for e in entries:
        if groups and (groups[-1][0].obs.slot_id, groups[-1][0].obs.image_ref) == (e.obs.slot_id, e.obs.image_ref):
            groups[-1].append(e)
        else:
            groups.append([e])
    for prev, cur in zip(groups, groups[1:]):
        if prev[0].obs.slot_id != cur[0].obs.slot_id or not (k := _overlap(prev, cur)):
            continue
        prev_known = [e for e in prev if e.book.call_number]
        cur_known = [e for e in cur if e.book.call_number]
        matched = dict(zip((id(e) for e in cur_known[:k]), prev_known[-k:]))
        last = cur.index(cur_known[k - 1])
        for e in cur[:last + 1]:   # 겹친 구간: 맞춘 책 + 그 사이·앞의 식별 못 한 책
            source = matched.get(id(e))
            e.book.status = ShelfOrderStatus.DUPLICATE
            # 앞 사진의 책도 그 앞 사진과 겹친 중복이면 처음 본 관측을 가리킨다
            e.book.duplicate_of = (source.book.duplicate_of or source.obs.id) if source else None


def _evaluate(db: Session, session_id: str) -> list[_Entry]:
    """서가 한 줄 순서로 정렬한 관측과 판정."""
    observations = _latest_observations(db, session_id)
    if not observations:
        return []
    identified = dict(db.execute(
        select(VerificationResult.observation_id, VerificationResult.book_copy_id)
        .where(VerificationResult.observation_id.in_([o.id for o in observations]))).all())
    copy_ids = {c for c in identified.values() if c} | {c.book_copy_id for o in observations for c in o.candidates}
    copies = {c.id: c for c in db.scalars(
        select(BookCopy).where(BookCopy.id.in_(copy_ids)).options(selectinload(BookCopy.book).load_only(Book.title)))}
    position = dict(db.execute(select(ShelfSlot.id, ShelfSlot.position)
                               .where(ShelfSlot.id.in_({o.slot_id for o in observations}))).all())
    image_start: dict[str, object] = {}
    for o in observations:
        image_start[o.image_ref] = min(image_start.get(o.image_ref, o.captured_at), o.captured_at)

    observations.sort(key=lambda o: (position.get(o.slot_id, 0), o.slot_id, image_start[o.image_ref], o.image_ref,
                                     o.order, o.id))
    scoped = any(o.check_scope for o in observations)
    entries = []
    for obs in observations:
        below = obs.check_scope == CheckScope.NONE
        held = below or _weak_evidence(obs, identified.get(obs.id), copies)
        call_number, title = (None, None) if held else _reference(obs, identified.get(obs.id), copies)
        entries.append(_Entry(obs, SlotOrderBook(
            order=obs.order, observation_id=obs.id, anchor_id=obs.anchor_id, book_copy_id=identified.get(obs.id),
            call_number=call_number,
            title=title, bbox=obs.bbox, uncertain=obs.uncertain, uncertain_reasons=obs.uncertain_reasons,
            check_scope=obs.check_scope,
            status=ShelfOrderStatus.IN_ORDER if call_number else ShelfOrderStatus.UNIDENTIFIED), held=held))

    if not scoped:   # 새 AI 형식은 후보 추정을 하지 않는다 (기준 미달은 미확인 + 재촬영)
        _infer_from_neighbors(entries, copies)
    _mark_overlaps(entries)
    for e in entries:
        if e.book.status is ShelfOrderStatus.UNIDENTIFIED:   # 겹친 구간이라 DUPLICATE가 된 책은 제외
            e.book.unidentified_reason = (UnidentifiedReason(e.obs.check_scope_reason or "LOW_IDENTIFICATION_SCORE")
                                          if e.obs.check_scope == CheckScope.NONE
                                          else UnidentifiedReason.LOW_OCR_CONFIDENCE if e.held
                                          else UnidentifiedReason.AMBIGUOUS if e.obs.candidates
                                          else UnidentifiedReason.NO_MATCH)
    known = [e for e in entries if e.book.call_number and e.book.status is not ShelfOrderStatus.DUPLICATE]
    if scoped:
        _judge_scoped(known)
        return entries
    # 복본 기호(c.N)는 비교하지 않는다: 같은 책 복본끼리의 순서는 오배가가 아니고, 복본 미확정 책도 있다
    wrong = out_of_order([base_call_number(e.book.call_number) for e in known])
    kept = [i for i in range(len(known)) if i not in wrong]
    for i in wrong:
        before = max((k for k in kept if k < i), default=None)
        after = min((k for k in kept if k > i), default=None)
        neighbors = [known[k].book.call_number for k in (before, after) if k is not None]
        mine = class_division(known[i].book.call_number, OUT_OF_PLACE_DIGITS)
        far = bool(neighbors) and all(class_division(n, OUT_OF_PLACE_DIGITS) != mine for n in neighbors)
        known[i].book.status = ShelfOrderStatus.OUT_OF_PLACE if far else ShelfOrderStatus.OUT_OF_ORDER
        known[i].book.neighbors = neighbors
    return entries


def _class_number(call_number: str) -> str:
    """분류번호 부분만 ('R 332.678 D748b c.2' → 'R 332.678', '811.86 공78ㅅ' → '811.86')."""
    prefix, tokens = split_prefix(call_number)
    return " ".join(t for t in (prefix, tokens[0] if tokens else "") if t)


def _judge_scoped(known: list[_Entry]) -> None:
    """검사 범위가 있는 관측(AI 정식 결과)의 판정. known은 서가 순서, 청구기호를 아는 책 (DUPLICATE 제외)."""
    pool = [e for e in known if e.obs.check_scope in (CheckScope.ORDER, CheckScope.PLACE)]
    # 1) 엉뚱한 책: 분류번호만으로 흐름 검사
    wrong = out_of_order([_class_number(e.book.call_number) for e in pool])
    kept = [i for i in range(len(pool)) if i not in wrong]
    for i in wrong:
        before = max((k for k in kept if k < i), default=None)
        after = min((k for k in kept if k > i), default=None)
        neighbors = [pool[k].book.call_number for k in (before, after) if k is not None]
        mine = class_division(pool[i].book.call_number, OUT_OF_PLACE_DIGITS)
        if neighbors and all(class_division(n, OUT_OF_PLACE_DIGITS) != mine for n in neighbors):
            pool[i].book.status = ShelfOrderStatus.OUT_OF_PLACE
            pool[i].book.neighbors = neighbors
    # 2) 순서: 엉뚱한 책이 아닌 ORDER 책끼리 전체 청구기호로 (복본 기호는 보지 않음)
    ordered = [e for e in pool if e.obs.check_scope == CheckScope.ORDER
               and e.book.status is not ShelfOrderStatus.OUT_OF_PLACE]
    wrong = out_of_order([base_call_number(e.book.call_number) for e in ordered])
    kept = [i for i in range(len(ordered)) if i not in wrong]
    for i in wrong:
        before = max((k for k in kept if k < i), default=None)
        after = min((k for k in kept if k > i), default=None)
        ordered[i].book.status = ShelfOrderStatus.OUT_OF_ORDER
        ordered[i].book.neighbors = [ordered[k].book.call_number for k in (before, after) if k is not None]
    for e in pool:
        if e.obs.check_scope == CheckScope.PLACE and e.book.status is ShelfOrderStatus.IN_ORDER:
            e.book.status = ShelfOrderStatus.IN_PLACE


def _count(books, status) -> int:
    return sum(b.status is status for b in books)


def _slot_result(session_id: str, slot_id: str, entries: list[_Entry]) -> SlotOrderCheck:
    by_image: dict[str, list[_Entry]] = defaultdict(list)
    for e in entries:
        by_image[e.obs.image_ref].append(e)   # entries가 이미 서가 순서라 사진 순서도 유지된다
    images = []
    for image_ref, group in by_image.items():
        books = [e.book for e in group]
        first = group[0].obs
        images.append(SlotOrderImage(
            image_ref=image_ref, image_url=f"/observations/{first.id}/image", image_width=first.image_width,
            image_height=first.image_height, out_of_order_count=_count(books, ShelfOrderStatus.OUT_OF_ORDER),
            out_of_place_count=_count(books, ShelfOrderStatus.OUT_OF_PLACE), books=books))
    return SlotOrderCheck(
        scan_session_id=session_id, slot_id=slot_id,
        out_of_order_count=sum(i.out_of_order_count for i in images),
        out_of_place_count=sum(i.out_of_place_count for i in images), images=images)


def check_slot_order(db: Session, session_id: str, slot_id: str) -> SlotOrderCheck:
    """칸 하나의 결과. 판정은 서가 전체 흐름으로 하고, 이 칸 책만 보여 준다."""
    get_session(db, session_id)
    return _slot_result(session_id, slot_id, [e for e in _evaluate(db, session_id) if e.obs.slot_id == slot_id])


def check_shelf_order(db: Session, session_id: str) -> ShelfOrderCheck:
    session = get_session(db, session_id)
    by_slot: dict[str, list[_Entry]] = defaultdict(list)
    for e in _evaluate(db, session_id):
        by_slot[e.obs.slot_id].append(e)
    slots = [_slot_result(session_id, slot_id, group) for slot_id, group in by_slot.items()]
    return ShelfOrderCheck(
        scan_session_id=session_id, shelf_id=session.shelf_id,
        out_of_order_count=sum(s.out_of_order_count for s in slots),
        out_of_place_count=sum(s.out_of_place_count for s in slots), slots=slots)


def record_sequence(db: Session, session_id: str) -> int:
    """AI 분석 완료 시점: 검증 결과에 흐름 판정을 기록하고, 엉뚱한 책은 관리자 검토로 넘긴다.

    이미 다른 처리(재관측 대기·검토·승인)가 걸린 결과의 workflow는 바꾸지 않는다. 엉뚱한 책 수를 돌려준다.
    commit은 호출한 쪽이 한다.
    """
    entries = {e.obs.id: e for e in _evaluate(db, session_id)}
    if not entries:
        return 0
    flagged = 0
    for v in db.scalars(select(VerificationResult).where(VerificationResult.observation_id.in_(list(entries)))):
        book = entries[v.observation_id].book
        v.sequence_status = book.status
        if book.status is ShelfOrderStatus.OUT_OF_PLACE:
            flagged += 1
            note = f"청구기호 흐름 이탈: {book.call_number} (앞뒤 {' / '.join(book.neighbors)})"
            v.note = f"{v.note}; {note}" if v.note else note
            if v.workflow_status is None:
                v.workflow_status = WorkflowStatus.REVIEW_REQUIRED
        elif book.unidentified_reason:   # 재관측 대상을 고를 때 쓰도록 미확인 이유를 남긴다
            note = f"흐름 검사 미확인: {book.unidentified_reason}"
            v.note = f"{v.note}; {note}" if v.note else note
    return flagged
