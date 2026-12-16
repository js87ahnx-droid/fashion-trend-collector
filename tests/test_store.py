import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from collector import store

NOW = datetime(2026, 10, 30, 10, 37, tzinfo=timezone.utc)
DETAIL = {"points": ["하나", "둘", "셋"], "so_what": ["의미"], "extra": "", "figure": None}


def item(i, **kw):
    base = {
        "id": f"hn-{i}", "title": f"t{i}", "url": f"https://example.com/{i}", "source": "feed",
        "region": "global", "outlet": "WWD", "cat": "brand", "headline": f"헤드라인 {i}", "tag": "5분", "detail": DETAIL, "score": 1,
        "collected_at": store.iso(NOW),
    }
    base.update(kw)
    return base


def test_existing_id_skipped():
    existing = [item(1)]
    out = store.dedupe_candidates([item(1, url="https://other.com/x"), item(2)], existing)
    assert [c["id"] for c in out] == ["hn-2"]


def test_same_url_keeps_higher_score():
    a = item(1, id="gn-1", outlet="Glossy", url="https://blog.dev/post", score=3)
    b = item(2, id="hn-2", url="https://www.blog.dev/post/", score=90)
    out = store.dedupe_candidates([a, b], [])
    assert [c["id"] for c in out] == ["hn-2"]


def test_url_already_stored_is_skipped():
    existing = [item(1, url="https://blog.dev/post")]
    assert store.dedupe_candidates([item(2, url="https://blog.dev/post")], existing) == []


def test_rank_interleaves_outlets_by_score():
    """S1 AC⑧ — 같은 source=feed라도 매체(outlet)가 다르면 번갈아 뽑힌다."""
    cands = [item(1, score=900), item(2, score=500), item(3, score=700),
             item(4, id="gn-4", outlet="Glossy", score=None), item(5, id="gn-5", outlet="Glossy", score=None)]
    assert [c["id"] for c in store.rank_for_run(cands)] == ["hn-1", "gn-4", "hn-3", "gn-5", "hn-2"]


def test_run_cap():
    _, added = store.add_items([], [item(i) for i in range(store.MAX_PER_RUN + 3)], NOW)
    assert len(added) == store.MAX_PER_RUN


def test_rejects_missing_v2_fields_and_bad_values():
    bad = [item(1, url="http://x.com"), item(2, cat="tip"), item(3, headline=""),
           item(4, detail={"points": ["하나뿐"]}), item(5, detail=None)]
    _, added = store.add_items([], bad + [item(6)], NOW)
    assert [a["id"] for a in added] == ["hn-6"]


def test_added_items_get_run_stamp_and_drop_none():
    _, added = store.add_items([], [item(1, score=None, collected_at="x", excerpt="본문")], NOW)
    assert added[0]["collected_at"] == "2026-10-30T10:37:00Z"
    assert "score" not in added[0] and "excerpt" not in added[0]


def test_replaces_marks_old_item():
    old = item(1)
    items, added = store.add_items([old], [item(2, replaces="hn-1"), item(3, replaces="hn-999")], NOW)
    assert old["superseded_by"] == "hn-2" and old["superseded_at"] == store.iso(NOW)
    assert added[0]["replaces"] == "hn-1"
    assert "replaces" not in added[1]                      # 없는 글을 가리키면 버림


def test_already_superseded_not_replaced_twice():
    old = item(1, superseded_by="hn-2", superseded_at=store.iso(NOW))
    _, added = store.add_items([old, item(2)], [item(3, replaces="hn-1")], NOW)
    assert old["superseded_by"] == "hn-2" and "replaces" not in added[0]


def test_prune_superseded_3_days_normal_7_days():
    items = [
        item(1, superseded_by="hn-2", superseded_at=store.iso(NOW - timedelta(days=4))),
        item(2, replaces="hn-1"),
        item(3, superseded_by="hn-2", superseded_at=store.iso(NOW - timedelta(days=2))),
        item(4, collected_at=store.iso(NOW - timedelta(days=8))),
        item(5, collected_at=store.iso(NOW - timedelta(days=6))),
    ]
    kept = store.prune(items, NOW)
    assert [i["id"] for i in kept] == ["hn-2", "hn-3", "hn-5"]
    assert "replaces" not in kept[0]                         # 지워진 hn-1 참조 정리


def test_figure_validation():
    assert store.clean_figure({"type": "flow", "steps": ["a", "b", "c"]})["steps"] == ["a", "b", "c"]
    assert store.clean_figure({"type": "flow", "steps": ["a"]}) is None
    assert store.clean_figure({"type": "svg", "raw": "<svg/>"}) is None
    bars = store.clean_figure({"type": "bars", "unit": "곳", "bars": [{"label": "전", "value": 7}, {"label": "후", "value": "30"},
                                                                    {"label": "후", "value": 30}]})
    assert bars["bars"] == [{"label": "전", "value": 7}, {"label": "후", "value": 30}]
    c = store.clean_figure({"type": "compare", "before": "x" * 500, "after": "y"})
    assert len(c["before"]) == 140 and c["before_label"] == "전"
    assert store.clean_figure({"type": "quote", "text": "요지", "speaker": "누군가"})["speaker"] == "누군가"


def test_old_schema_file_is_ignored(tmp_path):
    p = tmp_path / "items.json"
    store.save_json(p, {"items": [item(1)]})
    assert store.load_items(p) == []
    store.save_json(p, store.items_doc([item(1)]))
    assert len(store.load_items(p)) == 1


def test_buzz_kept_only_when_true():
    _, added = store.add_items([], [item(1, buzz=True), item(2, buzz="yes"), item(3)], NOW)
    assert added[0]["buzz"] is True
    assert "buzz" not in added[1] and "buzz" not in added[2]


def test_terms_cleaned():
    terms = [{"term": "MCP", "meaning": "AI에 외부 자료를 꽂아 쓰는 연결 방식"}, {"term": "", "meaning": "빈 용어"},
             {"term": "x" * 40, "meaning": "m" * 200}, "문자열", {"term": "a", "meaning": "b"}, {"term": "c", "meaning": "d"}]
    d = store.clean_detail(DETAIL | {"terms": terms})
    assert len(d["terms"]) == 3 and d["terms"][0]["term"] == "MCP"
    assert len(d["terms"][1]["term"]) == 20 and len(d["terms"][1]["meaning"]) == 80
    assert store.clean_detail(DETAIL)["terms"] == []


# --- S1: 패션 데이터 모델 ---

def test_region_and_outlet_required():
    """S1 AC③"""
    bad = [item(1, region=None), item(2, region="us"), item(3, outlet=""), item(4, outlet=None)]
    _, added = store.add_items([], bad + [item(5, region="kr")], NOW)
    assert [a["id"] for a in added] == ["hn-5"]


def test_brief_item_saved_with_single_point():
    """S1 AC④ — brief 글은 핵심 1개·so_what 비어도 저장, brief가 아니면 같은 detail로 저장 안 됨."""
    one = {"points": ["제목이 말하는 내용"], "so_what": [], "extra": "", "figure": None}
    _, added = store.add_items([], [item(1, brief=True, detail=one), item(2, detail=one)], NOW)
    assert [a["id"] for a in added] == ["hn-1"]
    assert added[0]["detail"]["points"] == ["제목이 말하는 내용"]


def test_brief_detail_drops_fields_outside_evidence():
    d = {"points": ["a", "b", "c"], "so_what": ["x"], "extra": "덧붙임", "terms": [{"term": "t", "meaning": "m"}],
         "figure": {"type": "flow", "steps": ["a", "b"]}}
    assert store.clean_detail(d, brief=True) == {"points": ["a"], "so_what": [], "extra": "", "figure": None, "terms": []}
    assert store.clean_detail({"points": []}, brief=True) is None


def test_new_fields_survive_add_items():
    """S1 AC⑤ — region·outlet·brief는 저장 뒤에도 남고, brief=False는 필드를 생략한다."""
    _, added = store.add_items([], [item(1, region="kr", outlet="한국섬유신문", brief=True,
                                         detail={"points": ["하나"]}), item(2, brief=False)], NOW)
    assert (added[0]["region"], added[0]["outlet"], added[0]["brief"]) == ("kr", "한국섬유신문", True)
    assert added[1]["region"] == "global" and "brief" not in added[1]


def test_empty_data_files_load(tmp_path):
    """S1 AC⑥ (일부) — 처음 만든 빈 data/ 형식이 그대로 읽힌다. 저장소의 data/는 운영 중 실제 데이터로 바뀌므로 tmp에서 확인."""
    store.save_json(tmp_path / "items.json", {"schema": 2, "items": []})
    assert store.load_items(tmp_path / "items.json") == []
    assert store.load_status(tmp_path / "status.json") == {"last_run": None, "sources": {}}


def test_repo_data_files_are_valid_json():
    """저장소 data/ 파일은 (비었든 운영 데이터든) 깨지지 않은 JSON이고 items.json은 현재 형식."""
    data = Path(__file__).resolve().parents[1] / "data"
    doc = json.loads((data / "items.json").read_text(encoding="utf-8"))
    assert doc.get("schema") == store.SCHEMA_VERSION and isinstance(doc.get("items"), list)
    for name in ("status.json", "skipped.json", "failures.json"):
        assert isinstance(json.loads((data / name).read_text(encoding="utf-8")), dict)


@pytest.mark.parametrize("seen, want", [
    ("글자", None), (3, None), ({}, None), ({"summary": " ", "body": 5}, None), (None, None),
    ({"summary": "요" * 400, "body": "본문"}, {"summary": "요" * 300, "body": "본문"}), ({"body": "본문", "x": 1}, {"body": "본문"}),
])
def test_seen_cells_cleaned_and_item_kept(seen, want):
    """v6 P2④⑤ — 칸이 깨져 와도 글은 저장되고, 빈 칸은 빠진다."""
    _, added = store.add_items([], [item(1, brief=True, detail={"points": ["하나"], "seen": seen})], NOW)
    assert len(added) == 1 and added[0]["detail"].get("seen") == want
