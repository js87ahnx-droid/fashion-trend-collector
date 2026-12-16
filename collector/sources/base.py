"""소스 공통 타입과 도우미."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime

BODY_MAX = 6000
EXCERPT_MAX = 300


@dataclass
class Context:
    now: datetime
    known_ids: set[str] = field(default_factory=set)
    notes: dict = field(default_factory=dict)   # 소스가 남기는 부분 실패 메모·매체별 건수 (status에 기록)


def raw(*, id, title, url, source, region, outlet, brief=False, score=None, comments=None, excerpt="",
        body="", published_at=None) -> dict:
    return {
        "id": id,
        "title": clean(title),
        "url": url,
        "source": source,
        "region": region,
        "outlet": outlet,
        "brief": brief,
        "score": score,
        "comments": comments,
        "excerpt": clean(excerpt)[:EXCERPT_MAX],
        "body": max(clean(body), clean(excerpt), key=len)[:BODY_MAX],   # 매체가 공개한 글 — 상세 작성 자료 (저장하지 않음)
        "published_at": published_at,
    }


TAG = re.compile(r"<[^>]+>")


def clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAG.sub(" ", s or ""))).strip()
