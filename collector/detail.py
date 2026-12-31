"""글 1건의 상세 — Claude Sonnet이 원문을 읽고 핵심·업계에 주는 의미·보강 설명·그래픽 명세를 쓴다.
Claude의 WebFetch만 막는 매체(article.BODY_ID)는 수집기가 받은 본문을 넘기고 도구는 주지 않는다. 못 받으면 brief.
brief 글(원문을 열지 않는 매체)은 도구 없이 제목·RSS 요약·RSS에 공개된 본문만으로 소개한다.
원문을 다 읽지 못한 일반 글도 버리지 않고 brief로 바꿔, 본 데까지만 칸(summary·body)에 나눠 담는다."""
from __future__ import annotations

import logging
import os
import re
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor

from . import article, classify, http
from .sources.base import BODY_MAX, EXCERPT_MAX

log = logging.getLogger("collector")

MODEL = os.environ.get("ANTHROPIC_DETAIL_MODEL", "claude-sonnet-5-5")   # 2026-11-13 사용자 결정(비용)
WORKERS = 4
WEB_FETCH = {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 1, "max_content_tokens": 4000}

HOST_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


def fetch_tool(url: str) -> dict | None:
    """원문 호스트(와 www를 붙이거나 뗀 주소)만 열 수 있는 web fetch 도구 — 글 속 문장이 다른 사이트를 열게 꾀어도 막힌다(2026-12-14 보안 점검).
    한글 도메인은 punycode로, 끝의 점은 떼고 쓴다. 그래도 호스트 모양이 이상하면 None — 원문을 열지 않고 수집된 본문만 쓴다."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if not HOST_RE.match(host):
        return None
    alt = host[4:] if host.startswith("www.") else "www." + host
    return WEB_FETCH | {"allowed_domains": [host, alt]}
MAX_CONTINUE = 3

STYLE = """문체:
- 독자는 국내 패션 회사 직장인(기획·MD·마케팅·영업)이다. 업계 말은 알지만 해외 기사(영어·프랑스어·이탈리아어)·금융 용어엔
  익숙하지 않을 수 있다. 원문이 외국어여도 모든 칸을 한국어로 쓴다.
  "~해요/~합니다"체, 짧은 문장.
- 회사·브랜드명·숫자·기간(분기 등)은 정확히 살린다. 금액은 원문 통화 그대로 쓰고 원화로 바꾸지 않는다.
- 연도와 때는 원문·근거에 적힌 대로 쓴다. "2024년"을 "지난해"로 바꾸거나 "지난해"를 특정 연도로 바꾸지 않는다.
  원문·근거에 때가 적혀 있지 않으면 "올해"·"지난해"·"최근" 같은 말을 덧붙이지 않는다(창립 연도와 "50주년"만 보고 "올해가 50주년"이라고 쓰지 않는다).
- 원문·근거에 없는 수치를 빼기·더하기·나누기로 만들어 쓰지 않는다(예: "온라인 64%"만 보고 "오프라인 36%"라고 쓰지 않는다).
  같은 값을 우리말 단위로 옮기는 것은 괜찮다("$1.2 billion"은 "12억 달러"). 그래픽의 값과 라벨도 같다.
- 어려운 말(EBITDA, 홀세일 등)은 쉬운 말로 바꾸거나, 꼭 필요하면 그대로 쓰고 terms에서 풀이한다.
"""

# 원문을 다 읽지 못한 글에서 채우는 칸 — 화면의 "공개된 부분만 정리했어요"
SEEN_RULE = """- 아래 '요약'과 '공개된 본문'은 매체가 공개한 자료다. 자료가 문장 중간에 잘렸으면("…", "[…]" 등) 뒷내용을 짐작해 채우지 말고 그 문장은 뺀다.
- points: 제목이 말하는 내용 한 문장(80자 이내) 1개. 제목에 없는 내용을 보태지 않는다.
- summary: '요약'이 전하는 내용을 우리말 1~2문장으로(120자 이내). 제목과 같은 말뿐이면 "".
- body: 실제로 본 본문에 더 나온 사실을 우리말 2~4문장으로(250자 이내). summary와 같은 말을 되풀이하지 않는다. 본문을 보지 못했으면 "".
- 이때는 용어 풀이 칸이 없으니 어려운 말은 쉬운 말로 바꿔 쓴다.
- 원문을 못 열었다는 말은 화면에 따로 나오니 쓰지 않는다."""

PROMPT = """너는 국내 패션 회사 직장인을 위한 업계 뉴스 큐레이터다. {how} 독자가 원문을 열지 않고도 무슨 일인지, 우리 일에 무슨 뜻인지 알 수 있게 한국어로 정리하라.

{style}
규칙:
- access: 무엇까지 보고 썼는지. full=원문을 끝까지 읽었거나 '공개된 본문'이 글 전체임(잘렸다는 표시가 있으면 전체가 아님), partial=본문을 일부만 봄(유료벽·잘린 글),
  title=제목과 요약만 봄.
- insufficient: 본 자료만으로는 핵심 3가지를 사실대로 쓸 수 없으면 true, 그 외엔 false.
- 원문 문장을 그대로 옮기지 말고 직접 요약한다. 직접 인용 금지.
- 원문에 없는 사실·숫자를 지어내지 않는다. 확인 못 한 부분은 쓰지 않는다.
- headline: 원문을 읽고 우리 헤드라인이 틀렸거나 과장됐으면 고친 헤드라인(한국어 45자 이내), 맞으면 그대로.

access가 full이고 insufficient가 false일 때:
- points: 무슨 일인지 핵심 3개, 각 한 문장 (80자 이내)
- so_what: 이 소식이 국내 패션 회사에 무엇을 뜻하는지 1~3개, 각 120자 이내. 원문에 근거가 있는 범위에서만,
  "~할 수 있어요"처럼 단정하지 않는 말로. 근거가 없으면 빈 배열.
- extra: 맥락·배경 1~3문장, 300자 이내. 없으면 "".
- figure: 이해를 확실히 돕는 경우에만 하나, 아니면 type="none".
  bars=원문에 있는 수치 비교(실적·점유율 등, bars 2~6개, unit), compare=전/후 또는 A/B 비교(before·after 각 70자 이내,
  라벨 각 12자 이내), flow=단계 흐름(steps 2~5개, 각 12자 이내), quote=인물의 핵심 주장 요지(직접 인용이 아닌 요지, speaker).
  쓰지 않는 필드는 빈 문자열·빈 배열·0으로.
- terms: 본문(headline·points·so_what·extra)에 남은 어려운 말 0~3개.
  term은 용어 그대로, meaning은 한 문장 풀이(60자 이내). 없으면 빈 배열.
- summary·body는 "".

그 밖일 때(원문을 다 읽지 못함):
{seen_rule}
- so_what·extra·terms는 비우고, figure는 type="none".

기사:
- 제목: {title}
- 매체: {outlet}
- 우리 헤드라인: {headline}
- 카테고리: {cat}
- 원문: {url}
- 요약: {summary}
- 공개된 본문: {body}
"""

HOW_FETCH = "아래 기사의 원문을 web_fetch로 읽고\n(실패하면 '요약'과 '공개된 본문'만 사용)"
HOW_GIVEN = "아래 '공개된 본문'은 기사 페이지에서 가져온 글 전체다(잘렸다는 표시가 있으면 앞부분). 다른 곳을 열지 말고 이것만 읽고"

BRIEF_PROMPT = """너는 국내 패션 회사 직장인을 위한 업계 뉴스 큐레이터다. 아래 기사는 원문을 열 수 없다(유료이거나 수집을 막은 매체).
아래 '근거'(제목·매체·요약·공개된 본문)만 보고 무슨 소식인지 한국어로 소개하라.

{style}
규칙:
- 근거에 없는 숫자·이유·인명·회사명·전망을 쓰지 않는다. 추측하지 않는다.
- 근거의 문장을 그대로 옮기지 말고 직접 요약한다. 직접 인용 금지.
- insufficient: 제목이 비었거나, 근거를 다 봐도 무슨 소식인지 알 수 없을 때만 true. 자료가 짧다는 이유로는 true로 하지 않는다.
- access: '공개된 본문'이 있으면 partial, 없으면 title.
- headline: 근거에 맞는 한국어 헤드라인(45자 이내). 우리 헤드라인이 근거와 맞으면 그대로.
{seen_rule}
- points의 한 문장은 "<매체>는 ~라고 전했어요" 식으로 쓴다.
- so_what·extra·terms는 비우고, figure는 type="none".

근거:
- 제목: {title}
- 매체: {outlet}
- 요약: {summary}
- 공개된 본문: {body}
- 우리 헤드라인: {headline}
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "access": {"type": "string", "enum": ["full", "partial", "title"]},
        "insufficient": {"type": "boolean"},
        "headline": {"type": "string"},
        "points": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
        "body": {"type": "string"},
        "so_what": {"type": "array", "items": {"type": "string"}},
        "extra": {"type": "string"},
        "figure": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["none", "compare", "flow", "bars", "quote"]},
                "title": {"type": "string"},
                "before": {"type": "string"},
                "after": {"type": "string"},
                "before_label": {"type": "string"},
                "after_label": {"type": "string"},
                "steps": {"type": "array", "items": {"type": "string"}},
                "unit": {"type": "string"},
                "bars": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"label": {"type": "string"}, "value": {"type": "number"}},
                        "required": ["label", "value"],
                        "additionalProperties": False,
                    },
                },
                "text": {"type": "string"},
                "speaker": {"type": "string"},
            },
            "required": ["type", "title", "before", "after", "before_label", "after_label",
                         "steps", "unit", "bars", "text", "speaker"],
            "additionalProperties": False,
        },
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"term": {"type": "string"}, "meaning": {"type": "string"}},
                "required": ["term", "meaning"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["access", "insufficient", "headline", "points", "summary", "body", "so_what", "extra", "figure", "terms"],
    "additionalProperties": False,
}


class Insufficient(classify.LLMError):
    """소개할 수 없는 글 — 다시 시도해도 같으므로 건너뛴 글로 기억한다."""


PUBLIC_BODY_MIN = 600   # 공개된 글이 이보다 길어야 '본문'으로 친다. 짧으면 요약


def evidence(item: dict) -> tuple[str, str]:
    """매체가 공개한 자료를 (요약, 본문)으로 나눈다. 없으면 빈 문자열."""
    body, excerpt = item.get("body") or "", item.get("excerpt") or ""
    if full := item.get("article"):      # 수집기가 받은 기사 본문 — 짧아도 본문이다
        return excerpt, full + (" …(여기서 잘림)" if len(full) >= article.ARTICLE_MAX else "")
    # 우리가 자른 자료는 잘렸다고 알린다 — 모델이 글 전체로 보지 않게
    if len(body) >= BODY_MAX:
        body += " …(여기서 잘림)"
    if len(excerpt) >= EXCERPT_MAX:
        excerpt += "…"
    return (excerpt, body) if len(body) > PUBLIC_BODY_MIN else (body or excerpt, "")


def settle(item: dict, data: dict) -> dict:
    """응답을 저장할 모양으로. 원문을 다 읽은 글이 아니면 brief로 바꾸고, 실제로 본 자료가 있는 칸만 남긴다."""
    headline = (data.pop("headline", "") or "").strip()[:60] or item["headline"]
    access, insufficient = data.pop("access", "title"), data.pop("insufficient", False)
    cells = {k: data.pop(k, "") for k in ("summary", "body")}
    points = [p for p in data.get("points") or [] if isinstance(p, str) and p.strip()]
    out = item | {"headline": headline}
    summary, body = evidence(item)
    if item.get("brief"):
        if insufficient and not body:
            raise Insufficient("제목만으로 무슨 소식인지 알 수 없음")
        partial = False              # 원문을 열지 않았으니 공개된 자료가 전부다
    elif access == "full" and not insufficient and len(points) >= 2:
        return out | {"detail": data}
    elif item.get("replaces"):
        raise Insufficient("저장된 소개와 같은 소식인데 원문을 다 읽지 못함")
    else:
        partial = access in ("partial", "full")   # full인데 핵심이 모자란 짧은 글도 본문을 본 것이다
        log.info("본 데까지만 저장(%s) %s", access, item["id"])
    seen = {"summary": cells["summary"] if summary or body or partial else "",
            "body": cells["body"] if body or partial else ""}
    return out | {"brief": True, "detail": {"points": points[:1] or [headline], "seen": seen}}


def with_article(item: dict, reader: article.Reader) -> dict:
    """직접 읽는 매체의 글이면 본문을 붙인다. 못 읽으면 brief — 원문을 봤는지를 모델 답에 맡기지 않는다.
    저장된 글을 대체하려던 글은 brief로 바꿀 수 없으니 실패로 두어 다음 회차에 다시 시도한다."""
    if item.get("brief") or not article.direct(item["url"]):
        return item
    try:
        return item | {"article": reader.read(item["url"])}
    except http.FetchError as e:
        if item.get("replaces"):
            raise
        log.warning("본문을 못 받아 공개된 자료만 씀 %s: %s", item["id"], e)
        return item | {"brief": True}


def write(item: dict, client, usage: classify.Usage | None = None, reader: article.Reader | None = None) -> dict:
    """item에 detail을 붙여 반환. 서버 도구가 pause_turn으로 멈추면 이어서 요청(글 1건 = 상세 1회로 센다)."""
    item = with_article(item, reader or article.Reader())
    summary, body = (x or "(없음)" for x in evidence(item))
    if item.get("brief"):        # 원문 페이지를 열지 않는다 — 도구 없음
        prompt = BRIEF_PROMPT.format(style=STYLE, title=item["title"], outlet=item.get("outlet", ""), summary=summary, body=body,
                                     headline=item["headline"], seen_rule=SEEN_RULE)
        tools = {}
    else:
        given = bool(item.get("article"))
        prompt = PROMPT.format(how=HOW_GIVEN if given else HOW_FETCH, style=STYLE, title=item["title"], outlet=item.get("outlet", ""), headline=item["headline"],
                               cat=item["cat"], url=item["url"], summary=summary, body=body, seen_rule=SEEN_RULE)
        tool = None if given else fetch_tool(item["url"])
        tools = {"tools": [tool]} if tool else {}   # 호스트가 이상하면 원문을 열지 않음
    messages = [{"role": "user", "content": prompt}]
    if usage:
        usage.count("detail_items")
    for _ in range(MAX_CONTINUE):
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=8000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            **tools,
            messages=messages,
        )
        if usage:
            usage.add(resp)
        if resp.stop_reason != "pause_turn":
            return settle(item, classify.final_json(resp))
        messages = messages + [{"role": "assistant", "content": resp.content}]
    raise classify.LLMError("pause_turn 반복 — 상세 작성 중단")


def write_all(items: list[dict], client, usage: classify.Usage | None = None
              ) -> tuple[list[dict], list[str], list[str], list[str]]:
    """여러 글을 병렬로. (성공 목록, 실패 사유, 근거 부족 id, 실패 id).
    실패한 글은 다음 회차에 다시 시도되고(2번 실패하면 호출한 쪽이 건너뛴 글로 기억), 근거 부족 글은 바로 기억한다."""
    reader = article.Reader()      # 회차마다 새로 — robots.txt를 글끼리 나눠 쓴다

    def one(it):
        try:
            return write(it, client, usage, reader), None
        except Insufficient as e:
            log.info("근거 부족으로 건너뜀 %s: %s", it["id"], e)
            return None, ("insufficient", it["id"])
        except Exception as e:
            log.warning("상세 실패 %s: %s", it["id"], e)
            return None, ("failed", it["id"], f"{it['id']}: {type(e).__name__}: {e}"[:200])

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(one, items))
    ok = [r for r, _ in results if r]
    errors = [e[2] for _, e in results if e and e[0] == "failed"]
    failed = [e[1] for _, e in results if e and e[0] == "failed"]
    thin = [e[1] for _, e in results if e and e[0] == "insufficient"]
    return ok, errors, thin, failed
