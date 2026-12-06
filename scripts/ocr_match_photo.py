"""서가 사진 → AI OCR 서버 → DB 매칭 결과 확인 (로봇·스캔 세션 없이, DB에 저장하지 않음).

실행 (프로젝트 폴더에서, .env에 AI_OCR_URL·AI_OCR_API_KEY 설정):
    .venv\\Scripts\\python -m scripts.ocr_match_photo 사진.jpg [사진2.png ...]

사진마다 책(order)별 매칭 결과를 출력하고, OCR 응답과 매칭 결과 전체를 data/ocr/<사진이름>_match.json에 저장한다.
"""
import json
import mimetypes
import sys
from pathlib import Path

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.schemas.ocr_match import OcrMatchRequest
from app.services.ai_ocr import OcrCallError, call_ocr
from app.services.ocr_match import match_ocr

OUT = Path("data/ocr")


def main(paths: list[str]) -> int:
    settings = get_settings()
    if not settings.ai_ocr_url:
        print(".env에 AI_OCR_URL을 넣어 주세요.")
        return 1
    if not paths:
        print(__doc__)
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    with SessionLocal() as db:
        for name in paths:
            path = Path(name)
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            print(f"\n=== {path.name} (AI OCR 요청 중…)")
            try:
                ocr = call_ocr(settings, path.read_bytes(), path.name, content_type, path.stem)
                result = match_ocr(db, OcrMatchRequest.model_validate({**ocr, "image_ref": path.stem}))
            except (OcrCallError, OSError, ValueError) as exc:
                print(f"실패: {exc}")
                continue
            for g in result.results:
                found = f"{g.book_copy_id or '-':<10} {g.matched_title or ''}"[:60]
                flag = " (AI 불확실: " + ", ".join(g.uncertain_reasons) + ")" if g.uncertain else ""
                print(f"{g.order:>3}. {g.match_status:<15} {g.match_score:<6} {found}{flag}")
                print(f"      OCR: {' / '.join(g.ocr_texts)[:80]}")
            out = OUT / f"{path.stem}_match.json"
            out.write_text(json.dumps({"ocr": ocr, "match": result.model_dump()}, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            print(f"저장: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
