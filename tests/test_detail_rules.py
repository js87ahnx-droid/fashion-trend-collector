"""정리 지시문 규칙 — 연도를 바꾸거나 수치를 계산해 쓰지 않게(2026-12-29, 노매뉴얼 기사 오류)."""
import json
from types import SimpleNamespace

import pytest

from collector import detail

ANSWER = {"access": "full", "insufficient": False, "headline": "제목", "points": ["하나", "둘", "셋"], "summary": "", "body": "",
          "so_what": [], "extra": "", "figure": {"type": "none"}, "terms": []}


@pytest.mark.parametrize("brief", [False, True])
def test_year_and_computed_number_rules_reach_the_model(brief):
    sent = []

    def create(**kw):
        sent.append(kw["messages"][0]["content"])
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(ANSWER))])

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    item = {"id": "x", "title": "제목", "headline": "제목", "outlet": "매체", "cat": "biz", "url": "https://example.com/a", "excerpt": "요약"}
    detail.write(item | ({"brief": True} if brief else {}), client)
    assert len(sent) == 1
    assert '"2024년"을 "지난해"로 바꾸거나 "지난해"를 특정 연도로 바꾸지 않는다' in sent[0]
    assert '때가 적혀 있지 않으면 "올해"·"지난해"·"최근" 같은 말을 덧붙이지 않는다' in sent[0]
    assert "빼기·더하기·나누기로 만들어 쓰지 않는다" in sent[0]
