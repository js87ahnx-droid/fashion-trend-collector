import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from collector import classify, detail, main, store
from collector.sources.base import raw

NOW = datetime(2026, 10, 30, 12, 37, tzinfo=timezone.utc)
DETAIL = {"access": "full", "insufficient": False, "points": ["핵심 하나", "핵심 둘", "핵심 셋"], "so_what": ["업계 의미"], "extra": "",
          "figure": {"type": "flow", "title": "", "before": "", "after": "", "before_label": "", "after_label": "",
                     "steps": ["입력", "출력"], "unit": "", "bars": [], "text": "", "speaker": ""}}


def msg(payload, stop_reason="end_turn"):
    text = json.dumps(payload, ensure_ascii=False)
    return SimpleNamespace(stop_reason=stop_reason,
                           content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)])


class FakeClient:
    """분류 요청과 상세 요청을 응답 형식(상세엔 insufficient 칸)으로 구분해 응답한다. brief 글 상세는 도구 없이 온다."""

    def __init__(self, classify_fn=None, detail_fn=None):
        self.classify_fn = classify_fn or (lambda kw: {"results": []})
        self.detail_fn = detail_fn or (lambda kw: msg(DETAIL))
        self.calls = []
        self.lock = threading.Lock()
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        with self.lock:
            self.calls.append(kw)
        if is_detail(kw):
            return self.detail_fn(kw)
        out = self.classify_fn(kw)
        return out if isinstance(out, SimpleNamespace) else msg(out)

    def classify_calls(self):
        return [c for c in self.calls if not is_detail(c)]


def is_detail(kw):
    return "insufficient" in kw["output_config"]["format"]["schema"]["properties"]


def r(id_, title, source="feed", region="global", outlet="WWD", **kw):
    return raw(id=id_, title=title, url=f"https://ex.com/{id_}", source=source, region=region, outlet=outlet, **kw)


def ids_in(kw):
    return [json.loads(l)["id"] for l in kw["messages"][0]["content"].splitlines() if l.startswith("{")]


def label_all(cat="brand", pick=5, replaces=""):
    return lambda kw: {"results": [{"id": i, "skip": False, "cat": cat, "headline": f"{i} 헤드라인", "tag": "5분",
                                    "why": "이유", "pick": pick, "replaces": replaces} for i in ids_in(kw)]}


def test_prefilter_drops_only_ads():
    """S1 AC⑦ — 업계 기사에 흔한 낱말은 남기고 광고 문구만 버린다."""
    cands = [
        r("f-1", "이마트 할인점 매출 3분기 감소"),
        r("f-2", "Brand X wholesale 확대"),
        r("f-3", "연말 이벤트 매출 2배"),
        r("f-4", "쿠폰 받기 — 오늘만"),
        r("f-5", "Best leggings, promo code inside"),
        r("f-6", "쿠팡 쿠폰 정책 변경, 판매자 부담 늘어"),
        r("f-7", "Holiday sales slow at department stores"),
    ]
    assert [c["id"] for c in classify.prefilter(cands)] == ["f-1", "f-2", "f-3", "f-6", "f-7"]


def test_classify_filters_and_sorts_by_pick():
    cands = [r("hn-1", "a"), r("hn-2", "b"), r("hn-3", "c"), r("hn-4", "d")]
    res = [
        {"id": "hn-1", "skip": False, "cat": "retail", "headline": "무료 CLI", "tag": "무료", "why": "w", "pick": 4, "replaces": "x-9"},
        {"id": "hn-2", "skip": True, "cat": "none", "headline": "", "tag": "", "why": "", "pick": 0, "replaces": ""},
        {"id": "hn-3", "skip": False, "cat": "model", "headline": "h", "tag": "t", "why": "", "pick": 9, "replaces": ""},
        {"id": "hn-4", "skip": False, "cat": "brand", "headline": "팁", "tag": "", "why": "", "pick": 15, "replaces": "gn-1"},
        {"id": "hn-9", "skip": False, "cat": "brand", "headline": "없는 id", "tag": "", "why": "", "pick": 5, "replaces": ""},
    ]
    client = FakeClient(lambda kw: {"results": res})
    stored = [{"id": "gn-1", "cat": "brand", "headline": "예전 팁", "brief": True}]
    out, skipped = classify.classify(cands, client, stored)
    assert [(o["id"], o["pick"], o["replaces"]) for o in out] == [("hn-4", 10, "gn-1"), ("hn-1", 4, None)]
    assert skipped == ["hn-2", "hn-3"]                     # 응답에 없는 id는 어느 쪽에도 없음
    assert out[0]["tag"] == "참고"
    prompt = client.calls[0]["messages"][0]["content"]
    assert "gn-1 | brand | true | 예전 팁" in prompt and client.calls[0]["fallbacks"] == "default"


def test_classify_excludes_superseded_from_stored():
    client = FakeClient()
    classify.classify([r("hn-1", "a")], client, [{"id": "gn-1", "cat": "brand", "headline": "옛 팁", "superseded_by": "x"}])
    assert "옛 팁" not in client.calls[0]["messages"][0]["content"]


def test_refusal_raises():
    with pytest.raises(classify.LLMError):
        classify.classify([r("hn-1", "a")], FakeClient(lambda kw: msg({"results": []}, "refusal")))


def test_detail_uses_web_fetch_and_continues_after_pause():
    seq = [msg({}, "pause_turn"), msg(DETAIL)]
    client = FakeClient(detail_fn=lambda kw: seq.pop(0))
    item = r("hn-1", "t") | {"headline": "h", "cat": "brand"}
    out = detail.write(item, client)
    assert out["detail"]["points"][0] == "핵심 하나"
    first, second = client.calls
    assert first["tools"][0]["type"] == "web_fetch_20260209"
    assert "https://ex.com/hn-1" in first["messages"][0]["content"]
    assert second["messages"][-1]["role"] == "assistant"


def test_detail_can_correct_headline():
    item = r("hn-1", "t") | {"headline": "2.1.312·313 점검", "cat": "brand"}
    out = detail.write(item, FakeClient(detail_fn=lambda kw: msg(DETAIL | {"headline": "2.1.313 점검"})))
    assert out["headline"] == "2.1.313 점검" and "headline" not in out["detail"]
    same = detail.write(item, FakeClient(detail_fn=lambda kw: msg(DETAIL | {"headline": " "})))
    assert same["headline"] == "2.1.312·313 점검"


def test_detail_failure_isolated():
    def det(kw):
        if "hn-2" in kw["messages"][0]["content"]:
            raise RuntimeError("fetch 실패")
        return msg(DETAIL)

    items = [r(f"hn-{i}", "t") | {"headline": "h", "cat": "brand"} for i in (1, 2, 3)]
    ok, errs, thin, failed = detail.write_all(items, FakeClient(detail_fn=det))
    assert [o["id"] for o in ok] == ["hn-1", "hn-3"] and "hn-2" in errs[0] and thin == [] and failed == ["hn-2"]


def label(id_="f-1", **kw):
    return r(id_, "t", **kw) | {"headline": "우리 헤드라인", "cat": "brand", "pick": 7, "replaces": None}


def write_with(item, **answer):
    return detail.write(item, FakeClient(detail_fn=lambda kw: msg(DETAIL | {"summary": "요약 칸", "body": "본문 칸"} | answer)))


@pytest.mark.parametrize("answer", [{"access": "full", "insufficient": True}, {"access": "partial", "insufficient": False},
                                    {"access": "title", "insufficient": False}, {"access": "full", "points": ["하나뿐"]}])
def test_unread_article_becomes_brief(answer):
    """v6 P2① — 원문을 다 읽지 못한 일반 글은 버리지 않고 brief로."""
    out = write_with(label(excerpt="RSS 요약"), **answer)
    assert out["brief"] is True and len(out["detail"]["points"]) == 1 and out["detail"]["seen"]["summary"] == "요약 칸"


def test_unread_article_without_points_uses_headline():
    out = write_with(label(), access="title", points=[" "], headline="")
    assert out["detail"]["points"] == ["우리 헤드라인"]


def test_fully_read_article_has_no_seen():
    """v6 P2⑦."""
    out = write_with(label(excerpt="요약"), access="full", insufficient=False)
    assert out["brief"] is False and len(out["detail"]["points"]) == 3
    assert not {"seen", "summary", "body", "access", "insufficient"} & set(out["detail"])


@pytest.mark.parametrize("kw, access, want", [
    ({}, "title", ("", "")),                                              # 자료가 제목뿐이면 두 칸 모두 비움
    ({"excerpt": "요약"}, "title", ("요약 칸", "")),                         # 요약만 있으면 본문 칸은 비움
    ({}, "full", ("요약 칸", "본문 칸")),                                    # 끝까지 읽었지만 핵심 3개가 안 나오는 짧은 글
    ({}, "partial", ("요약 칸", "본문 칸")),                                 # 원문 일부를 직접 봄
    ({"excerpt": "요약", "body": "본" * 700}, "title", ("요약 칸", "본문 칸")),
    ({"excerpt": "요약", "brief": True}, "partial", ("요약 칸", "")),         # 원문을 열지 않는 매체는 access를 믿지 않음
    ({"excerpt": "요약", "brief": True, "body": "본" * 700}, "partial", ("요약 칸", "본문 칸")),
    ({"brief": True}, "partial", ("", "")),
])
def test_cells_need_evidence(kw, access, want):
    """v6 P2③ — 자료가 없는 칸은 모델이 채워 와도 비운다."""
    seen = write_with(label(**kw), access=access, insufficient=access == "full")["detail"]["seen"]
    assert (seen["summary"], seen["body"]) == want


def test_only_two_reasons_to_skip():
    """v6 P2② — 저장된 소개를 대체하려던 글, 제목 뜻을 알 수 없고 본문도 없는 brief 글만 건너뛴다."""
    items = [label("f-1") | {"replaces": "g-1"}, label("g-2", brief=True), label("g-3", brief=True, body="본" * 700), label("f-4")]
    client = FakeClient(detail_fn=lambda kw: msg(DETAIL | {"insufficient": True}))
    ok, errs, thin, failed = detail.write_all(items, client)
    assert [o["id"] for o in ok] == ["g-3", "f-4"] and thin == ["f-1", "g-2"] and errs == [] and failed == []


def test_public_text_reaches_prompts():
    for brief in (True, False):
        client = FakeClient()
        detail.write(label(excerpt="짧은 요약", body="공개 본문 " * 150, brief=brief), client)
        prompt = client.calls[0]["messages"][0]["content"]
        assert "- 요약: 짧은 요약\n- 공개된 본문: 공개 본문 공개" in prompt
        assert "짐작해 채우지 말고" in prompt and "그대로 옮기지 말고" in prompt and "비워도 된다" not in prompt


def test_cut_text_is_marked_and_missing_access_is_not_full():
    summary, body = detail.evidence(r("f-1", "t", excerpt="요" * 400, body="본" * 9000))
    assert summary.endswith("요…") and body.endswith("…(여기서 잘림)")
    assert detail.evidence(r("f-1", "t", excerpt="짧음", body="본" * 700)) == ("짧음", "본" * 700)
    answer = {k: v for k, v in DETAIL.items() if k != "access"}
    assert detail.write(label(), FakeClient(detail_fn=lambda kw: msg(answer)))["brief"] is True


def test_seen_saved_end_to_end(tmp_path):
    ans = DETAIL | {"access": "partial", "insufficient": True, "summary": "요약", "body": "가" * 600}
    main.run(NOW, tmp_path, FakeClient(label_all(), lambda kw: msg(ans)), sources=[("feeds", Many(1))])
    it = store.load_items(tmp_path / "items.json")[0]
    assert it["brief"] is True and "pick" not in it and it["detail"]["seen"] == {"summary": "요약", "body": "가" * 500}


class Boom:
    @staticmethod
    def fetch(ctx):
        raise RuntimeError("소스 다운")


class Good:
    @staticmethod
    def fetch(ctx):
        return [r("hn-10", "Claude agent memory tips", score=50),
                r("hn-11", "Gardening news"),
                r("hn-12", "GPT prompt trick", score=5)]


def test_run_end_to_end(tmp_path, monkeypatch):
    old = {"id": "hn-1", "title": "old", "url": "https://ex.com/old", "source": "feed", "region": "global",
           "outlet": "WWD", "cat": "brand", "headline": "옛",
           "tag": "t", "detail": DETAIL, "collected_at": store.iso(NOW - timedelta(days=8))}
    store.save_json(tmp_path / "items.json", store.items_doc([old]))
    client = FakeClient(label_all())
    st = main.run(NOW, tmp_path, client, sources=[("boom", Boom), ("feeds", Good)])

    items = store.load_items(tmp_path / "items.json")
    assert sorted(i["id"] for i in items) == ["hn-10", "hn-11", "hn-12"]   # 8일 지난 글 삭제
    it = items[0]
    assert it["collected_at"] == st["last_run"] and it["detail"]["figure"]["type"] == "flow"
    assert "body" not in it and "excerpt" not in it
    assert "소스 다운" in st["sources"]["boom"]["error"]
    assert st["sources"]["feeds"] == {"fetched": 3, "kept": 3}             # source=feed → feeds로 묶여 셈
    assert len(client.classify_calls()) == 1 and len(client.calls) == 4      # 분류 1 + 상세 3


def test_run_replacement_marks_old(tmp_path):
    """S4 AC③ — 저장된 brief 글을 원문을 읽은 새 글이 replaces로 대체."""
    class BriefFirst:
        @staticmethod
        def fetch(ctx):
            return [r("hn-10", "Burberry sales firm in China", brief=True)]

    one = {"points": ["제목 기준 한 줄"], "so_what": [], "extra": "", "figure": None, "terms": []}
    main.run(NOW, tmp_path, FakeClient(label_all(), lambda kw: msg(one)), sources=[("feeds", BriefFirst)])

    class Newer:
        @staticmethod
        def fetch(ctx):
            return [r("hn-20", "Better Claude agent memory approach")]

    main.run(NOW + timedelta(hours=1), tmp_path, FakeClient(label_all(replaces="hn-10")), sources=[("feeds", Newer)])
    items = {i["id"]: i for i in store.load_items(tmp_path / "items.json")}
    assert items["hn-10"]["superseded_by"] == "hn-20" and items["hn-20"]["replaces"] == "hn-10"


def test_run_without_key_still_updates_last_run(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    st = main.run(NOW, tmp_path, None, sources=[("feeds", Good)])
    assert st["last_run"] == "2026-10-30T12:37:00Z"
    assert "ANTHROPIC_API_KEY" in st["run"]["note"]
    assert store.load_items(tmp_path / "items.json") == []


def test_skipped_ids_remembered_and_expire(tmp_path):
    def judge(kw):
        return {"results": [{"id": i, "skip": i == "hn-12", "cat": "none" if i == "hn-12" else "brand",
                             "headline": "h", "tag": "t", "why": "", "pick": 1, "replaces": ""} for i in ids_in(kw)]}

    main.run(NOW, tmp_path, FakeClient(judge), sources=[("feeds", Good)])
    mem = json.loads((tmp_path / "skipped.json").read_text(encoding="utf-8"))
    assert list(mem) == ["hn-12"]
    client = FakeClient()
    main.run(NOW + timedelta(hours=1), tmp_path, client, sources=[("feeds", Good)])
    assert client.calls == []                                # 건너뛴 글을 다시 보내지 않음
    client = FakeClient(judge)
    main.run(NOW + timedelta(days=9), tmp_path, client, sources=[("feeds", Good)])
    assert ids_in(client.calls[0]) == ["hn-12"]              # 8일 지나면 기억에서 빠짐
    st = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert "skipped" not in st


def test_second_run_skips_known(tmp_path):
    main.run(NOW, tmp_path, FakeClient(label_all()), sources=[("feeds", Good)])
    client = FakeClient()
    st = main.run(NOW + timedelta(hours=1), tmp_path, client, sources=[("feeds", Good)])
    assert client.calls == [] and st["run"]["added"] == 0


def test_buzz_and_terms_saved_and_prompts_ask_plain_language(tmp_path, monkeypatch):

    def labels(kw):
        out = label_all()(kw)
        out["results"][0]["buzz"] = True
        return out

    terms = [{"term": "MCP", "meaning": "AI에 외부 자료를 꽂아 쓰게 하는 연결 방식이에요"}]
    client = FakeClient(labels, lambda kw: msg(DETAIL | {"terms": terms}))
    main.run(NOW, tmp_path, client, sources=[("feeds", Good)])
    items = {i["id"]: i for i in store.load_items(tmp_path / "items.json")}
    assert items["hn-10"]["buzz"] is True and "buzz" not in items["hn-12"]
    assert items["hn-10"]["detail"]["terms"] == terms
    cls = client.classify_calls()[0]["messages"][0]["content"]
    det = [c for c in client.calls if c.get("tools")][0]["messages"][0]["content"]
    assert "패션 회사" in cls and "brief" in cls and "buzz" in cls
    assert "terms" in det and "~해요/~합니다" in det
    assert "buzz" in classify.CLASSIFY_SCHEMA["properties"]["results"]["items"]["required"]
    assert "terms" in detail.SCHEMA["required"]


def test_status_lists_every_outlet(tmp_path, monkeypatch):
    """S1 AC⑩ — status.sources.feeds.outlets에 FEEDS의 모든 매체가 나온다(0건 매체 포함)."""
    from collector import http
    from collector.sources import feeds

    monkeypatch.setattr(feeds, "FEEDS", (feeds.Feed("a", "https://a/feed", "A매체", "kr", 3, timedelta(days=7)),
                                         feeds.Feed("b", "https://b/feed", "B매체", "global", 3, timedelta(days=7))))
    monkeypatch.setattr(http, "get_text", lambda url, **kw: "<rss><channel></channel></rss>")
    st = main.run(NOW, tmp_path, None)
    assert st["sources"]["feeds"]["outlets"] == {"A매체": {"fetched": 0}, "B매체": {"fetched": 0}}



# --- S4: 분류 ---

def test_prompt_carries_brief_values_and_replace_rule():
    """S4 AC② — 후보·저장 글의 brief 값과 'brief 글은 replaces' 문구가 프롬프트에 들어간다."""
    client = FakeClient()
    classify.classify([r("g-1", "BoF title", source="gnews", brief=True), r("f-2", "WWD title")], client,
                      [{"id": "s-1", "cat": "brand", "headline": "저장 brief", "brief": True},
                       {"id": "s-2", "cat": "retail", "headline": "저장 일반"}])
    prompt = client.calls[0]["messages"][0]["content"]
    lines = {json.loads(l)["id"]: json.loads(l) for l in prompt.splitlines() if l.startswith("{")}
    assert lines["g-1"]["brief"] is True and lines["f-2"]["brief"] is False
    assert lines["g-1"]["outlet"] == "WWD" and lines["g-1"]["region"] == "global"
    assert "s-1 | brand | true | 저장 brief" in prompt and "s-2 | retail | false | 저장 일반" in prompt
    assert "저장된 글이 brief=true이고 이 글이 brief=false면 skip 대신 replaces" in prompt


def test_new_brief_replacing_is_skipped_not_saved(tmp_path):
    """S4 AC②-2 — 새 brief 글이 저장된 글을 replaces로 가리키면 저장하지 않고 건너뛴 글로 기억."""
    main.run(NOW, tmp_path, FakeClient(label_all()), sources=[("feeds", Good)])

    class BriefDup:
        @staticmethod
        def fetch(ctx):
            return [r("g-9", "Same story via BoF", source="gnews", brief=True)]

    main.run(NOW + timedelta(hours=3), tmp_path, FakeClient(label_all(replaces="hn-10")), sources=[("gnews", BriefDup)])
    items = {i["id"]: i for i in store.load_items(tmp_path / "items.json")}
    assert "g-9" not in items and "superseded_by" not in items["hn-10"]
    assert "g-9" in json.loads((tmp_path / "skipped.json").read_text(encoding="utf-8"))


def test_normal_item_cannot_replace_normal_item():
    """대체는 저장된 brief 글만 — 일반 글끼리는 replaces를 버린다."""
    client = FakeClient(label_all(replaces="s-2"))
    out, _ = classify.classify([r("f-3", "x")], client, [{"id": "s-2", "cat": "retail", "headline": "일반"}])
    assert out[0]["replaces"] is None


def test_brief_never_picked(tmp_path):
    """S4 AC④ — 가짜 응답이 brief 글에 높은 pick을 줘도 저장본엔 pick 없음."""
    class Mixed:
        @staticmethod
        def fetch(ctx):
            return [r("g-1", "BoF scoop", source="gnews", brief=True), r("f-1", "WWD story")]

    one = {"points": ["한 줄"], "so_what": [], "extra": "", "figure": None, "terms": []}
    client = FakeClient(label_all(pick=9), lambda kw: msg(one if "g-1" in kw["messages"][0]["content"] else DETAIL))
    main.run(NOW, tmp_path, client, sources=[("feeds", Mixed)])
    items = {i["id"]: i for i in store.load_items(tmp_path / "items.json")}
    assert "pick" not in items["g-1"] and items["g-1"]["brief"] is True
    assert items["f-1"]["pick"] == 9



# --- S5: 상세 ---

def detail_calls_of(client):
    return [c for c in client.calls if is_detail(c)]


def test_detail_models_tools_and_brief_prompt():
    """S5 AC① — brief 글엔 도구 없음, 일반 글엔 web fetch 1회, 상세는 Sonnet·분류는 Opus."""
    client = FakeClient(label_all())
    classify.classify([r("f-1", "x")], client)
    assert client.calls[0]["model"] == "claude-opus-5-5"
    one = {"points": ["한 줄"], "so_what": [], "extra": "", "figure": None, "terms": []}
    client = FakeClient(detail_fn=lambda kw: msg(one if "원문을 열 수 없다" in kw["messages"][0]["content"] else DETAIL))
    detail.write(r("g-1", "BoF scoop", brief=True, excerpt="요약 문장") | {"headline": "h", "cat": "brand"}, client)
    detail.write(r("f-1", "WWD story") | {"headline": "h", "cat": "brand"}, client)
    brief_call, normal_call = client.calls
    assert "tools" not in brief_call and brief_call["model"] == "claude-sonnet-5-5"
    assert "요약 문장" in brief_call["messages"][0]["content"] and "근거에 없는 숫자" in brief_call["messages"][0]["content"]
    assert normal_call["tools"][0]["max_uses"] == 1 and normal_call["tools"][0]["max_content_tokens"] == 4000
    assert normal_call["tools"][0]["allowed_domains"] == ["ex.com", "www.ex.com"]          # v5: 원문 호스트만 열림
    assert detail.fetch_tool("https://www.Vogue.com/a")["allowed_domains"] == ["www.vogue.com", "vogue.com"]
    assert detail.fetch_tool("https://한겨레.kr/a")["allowed_domains"] == ["xn--h89at9srwx.kr", "www.xn--h89at9srwx.kr"]
    assert detail.fetch_tool("https://ex.com./a")["allowed_domains"][0] == "ex.com"
    assert detail.fetch_tool("https://localhost/a") is None and detail.fetch_tool("not a url") is None
    client = FakeClient(detail_fn=lambda kw: msg(DETAIL))
    detail.write(r("f-2", "x") | {"url": "https://intranet/a", "headline": "h", "cat": "brand"}, client)
    assert "tools" not in client.calls[0]                                                    # 호스트가 이상하면 원문을 열지 않음
    assert normal_call["model"] == "claude-sonnet-5-5"


def test_brief_detail_extra_fields_dropped(tmp_path):
    """S5 AC② — brief 응답에 so_what·figure·extra·terms가 와도 저장본엔 비어 있음."""
    class B:
        @staticmethod
        def fetch(ctx):
            return [r("g-1", "BoF scoop", source="gnews", brief=True)]

    full = DETAIL | {"terms": [{"term": "t", "meaning": "m"}], "extra": "추측"}
    main.run(NOW, tmp_path, FakeClient(label_all(), lambda kw: msg(full)), sources=[("gnews", B)])
    d = store.load_items(tmp_path / "items.json")[0]["detail"]
    assert d == {"points": ["핵심 하나"], "so_what": [], "extra": "", "figure": None, "terms": []}


class Many:
    def __init__(self, n_normal=0, n_brief=0, prefix="f"):
        self.items = [r(f"{prefix}-n{i}", f"normal {i}") for i in range(n_normal)] + \
                     [r(f"{prefix}-b{i}", f"brief {i}", source="gnews", brief=True) for i in range(n_brief)]

    def fetch(self, ctx):
        return [i for i in self.items if i["id"] not in ctx.known_ids]


def test_daily_cap_counts_calls_not_saves(tmp_path):
    """S5 AC③ / v3 C1⑤ — 24시간 안 상세 호출 118회 + 후보 5건 → 상세 2회만, deferred 3, 이후 120개. 다음 회차는 분류도 안 함."""
    store.save_json(tmp_path / "status.json", {"detail_calls": [store.iso(NOW - timedelta(hours=h % 23 + 0.5)) for h in range(118)]
                                                + [store.iso(NOW - timedelta(hours=30))]})
    client = FakeClient(label_all())
    st = main.run(NOW, tmp_path, client, sources=[("feeds", Many(5))])
    assert len(detail_calls_of(client)) == 2
    assert len(st["detail_calls"]) == 120 and st["run"]["deferred"] == 3       # 30시간 전 기록은 빠짐
    client = FakeClient(label_all())
    st = main.run(NOW + timedelta(minutes=5), tmp_path, client, sources=[("feeds", Many(5, prefix="g"))])
    assert client.calls == [] and "하루 상한" in st["run"]["note"]             # 상한이면 분류도 안 함


def test_insufficient_and_failures_still_count(tmp_path):
    """S5 AC③-2 — 원문을 못 읽은 글(brief로 저장)·예외도 detail_calls에 셈."""
    def det(kw):
        text = kw["messages"][0]["content"]
        if "normal 0" in text:
            return msg(DETAIL | {"insufficient": True})
        if "normal 1" in text:
            raise RuntimeError("fetch 실패")
        return msg(DETAIL)

    st = main.run(NOW, tmp_path, FakeClient(label_all(), det), sources=[("feeds", Many(3))])
    assert len(st["detail_calls"]) == 3 and st["run"]["added"] == 2


def test_detail_calls_carry_over_runs(tmp_path):
    """S5 AC③-3 — 1회차 기록이 2회차로 이어지고, 수집 소스가 예외를 내도 이어진다."""
    main.run(NOW, tmp_path, FakeClient(label_all()), sources=[("feeds", Many(2))])
    st = main.run(NOW + timedelta(hours=3), tmp_path, FakeClient(label_all()), sources=[("boom", Boom)])
    assert len(st["detail_calls"]) == 2
    st = main.run(NOW + timedelta(hours=25), tmp_path, FakeClient(label_all()), sources=[("boom", Boom)])
    assert st["detail_calls"] == []                                           # 24시간 지나면 빠짐


def test_two_failures_then_skipped(tmp_path):
    """S5 AC③-4 — 같은 글이 두 회차 연속 상세 예외 → 3회차 후보에서 빠짐."""
    def boom(kw):
        raise RuntimeError("파싱 오류")

    src = Many(1)
    main.run(NOW, tmp_path, FakeClient(label_all(), boom), sources=[("feeds", src)])
    assert "f-n0" not in json.loads((tmp_path / "skipped.json").read_text(encoding="utf-8"))
    main.run(NOW + timedelta(hours=3), tmp_path, FakeClient(label_all(), boom), sources=[("feeds", src)])
    assert "f-n0" in json.loads((tmp_path / "skipped.json").read_text(encoding="utf-8"))
    assert len(json.loads((tmp_path / "failures.json").read_text(encoding="utf-8"))["f-n0"]) == 2
    client = FakeClient(label_all())
    main.run(NOW + timedelta(hours=6), tmp_path, client, sources=[("feeds", src)])
    assert client.calls == []


def test_brief_gets_four_slots():
    """S5 AC③-5 / v3 C1① — 일반 16 + brief 6 → 상세 10건 중 brief 4, 일반 6."""
    labeled = [r(f"n{i}", "x") | {"pick": 19 - i} for i in range(16)] + [r(f"b{i}", "y", brief=True) | {"pick": 0} for i in range(6)]
    got = [g["id"] for g in main.pick_for_detail(labeled, 10)]
    assert got == [f"n{i}" for i in range(6)] + ["b0", "b1", "b2", "b3"]
    assert [g["id"] for g in main.pick_for_detail(labeled[15:], 10)] == ["n15", "b0", "b1", "b2", "b3", "b4", "b5"]   # 남는 자리는 서로 채움


@pytest.mark.parametrize("n,briefs", [(10, 4), (9, 3), (8, 2), (7, 1), (6, 0), (3, 0)])
def test_brief_share_shrinks_first(n, briefs):
    """v3 C1② — 자리가 줄면 brief 몫부터 줄인다."""
    labeled = [r(f"n{i}", "x") | {"pick": 19 - i} for i in range(16)] + [r(f"b{i}", "y", brief=True) | {"pick": 0} for i in range(6)]
    got = main.pick_for_detail(labeled, n)
    assert len(got) == n and sum(bool(g.get("brief")) for g in got) == briefs


def _kr_mix(n_kr, n_gl, kr_first=True):
    kr = [r(f"k{i}", f"국내{i}", brief=True, region="kr", outlet="어패럴뉴스") | {"pick": 0} for i in range(n_kr)]
    gl = [r(f"g{i}", f"해외{i}", brief=True) | {"pick": 0} for i in range(n_gl)]
    normal = [r(f"n{i}", "x") | {"pick": 19 - i} for i in range(8)]
    return normal + (kr + gl if kr_first else gl + kr)


def _count(got):
    ids = [g["id"] for g in got]
    return sum(i.startswith("k") for i in ids), sum(i.startswith("g") for i in ids)


@pytest.mark.parametrize("n_kr,n_gl,n,want", [
    (3, 4, 10, (2, 2)),    # 국내 3건이어도 4자리 중 절반(2)까지만 먼저
    (1, 4, 10, (1, 3)),
    (0, 4, 10, (0, 4)),
    (3, 4, 8, (1, 1)),     # 자리 8 → brief 2 → 국내 1·해외 1 (예전 2자리 규칙과 같음)
    (3, 4, 9, (2, 1)),     # 자리 9 → brief 3 → 국내 2(올림)·해외 1
    (3, 1, 10, (3, 1)),    # 해외가 모자라면 남은 국내로 채움
])
def test_korean_brief_quota(n_kr, n_gl, n, want):
    """v3 C1③ — brief 자리의 절반(올림)까지 국내 먼저. 국내 글이 pick 순서상 앞이어도 그 이상은 안 가져감."""
    assert _count(main.pick_for_detail(_kr_mix(n_kr, n_gl), n)) == want
    assert _count(main.pick_for_detail(_kr_mix(n_kr, n_gl, kr_first=False), n)) == want


def test_korean_brief_keeps_pick_order():
    """국내 글끼리도 pick(입력) 순서대로 — k0·k1이 먼저, 해외도 g0·g1."""
    got = [g["id"] for g in main.pick_for_detail(_kr_mix(3, 4), 10)]
    assert got == [f"n{i}" for i in range(6)] + ["k0", "k1", "g0", "g1"]


def test_twelve_runs_a_day_never_starve(tmp_path):
    """S5 AC③-6 / v3 C1④ — 하루 12회차(2시간 간격, 회차마다 후보 15건) → 회차마다 상세 10건, 0건인 회차 없음."""
    per_run = []
    for k in range(12):
        client = FakeClient(label_all())
        main.run(NOW + timedelta(hours=2 * k), tmp_path, client, sources=[("feeds", Many(15, prefix=f"r{k}"))])
        per_run.append(len(detail_calls_of(client)))
    assert per_run == [10] * 12


def test_store_cap_matches_detail_cap():
    """v3 C1⑥ — 저장 상한이 상세 상한보다 작으면 상세를 하고도 저장 못 한다."""
    assert store.MAX_PER_RUN == main.DETAIL_PER_RUN == 10


def test_usage_recorded_by_model(tmp_path):
    """사용량 — 회차 합계와 최근 24시간 목록, 응답 모델별 토큰."""
    def with_usage(payload, model):
        m = msg(payload)
        m.model = model
        m.usage = SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=5,
                                  server_tool_use=SimpleNamespace(web_fetch_requests=1))
        return m

    client = FakeClient(lambda kw: with_usage(label_all()(kw), "claude-opus-5-5"),
                        lambda kw: with_usage(DETAIL, "claude-sonnet-5-5"))
    st = main.run(NOW, tmp_path, client, sources=[("feeds", Many(2))])
    u = st["run"]["usage"]
    assert (u["classify_calls"], u["detail_items"], u["api_requests"], u["web_fetches"]) == (1, 2, 3, 3)
    assert u["by_model"]["claude-opus-5-5"] == {"input_tokens": 105, "output_tokens": 20}
    assert u["by_model"]["claude-sonnet-5-5"] == {"input_tokens": 210, "output_tokens": 40}
    assert st["usage_24h"][0]["usage"] == u
    st2 = main.run(NOW + timedelta(hours=25), tmp_path, FakeClient(), sources=[("feeds", Many(0))])
    assert st2["usage_24h"] == []



# --- S9 리뷰 반영 ---

def test_rejected_detail_counts_as_failure(tmp_path, monkeypatch):
    """상세는 왔지만 저장 검증에서 떨어진 일반 글 — 두 번이면 건너뛴 글로."""
    bad = {"points": ["하나뿐"], "so_what": [], "extra": "", "figure": None, "terms": []}
    monkeypatch.setattr(store, "valid_item", lambda item: False)
    src = Many(1)
    st = main.run(NOW, tmp_path, FakeClient(label_all(), lambda kw: msg(bad)), sources=[("feeds", src)])
    assert st["run"]["added"] == 0 and "형식 불량" in st["run"]["note"]
    main.run(NOW + timedelta(hours=3), tmp_path, FakeClient(label_all(), lambda kw: msg(bad)), sources=[("feeds", src)])
    assert "f-n0" in json.loads((tmp_path / "skipped.json").read_text(encoding="utf-8"))
    client = FakeClient(label_all())
    main.run(NOW + timedelta(hours=6), tmp_path, client, sources=[("feeds", src)])
    assert client.calls == []


def test_brief_slots_shrink_first_when_room_is_small():
    """하루 상한 막판(자리 1~3)에는 일반 글이 먼저."""
    labeled = [r(f"n{i}", "x") | {"pick": 9 - i} for i in range(4)] + [r(f"b{i}", "y", brief=True) | {"pick": 0} for i in range(3)]
    assert [g["id"] for g in main.pick_for_detail(labeled, 1)] == ["n0"]
    assert [g["id"] for g in main.pick_for_detail(labeled, 3)] == ["n0", "n1", "n2"]
    assert [g["id"] for g in main.pick_for_detail(labeled, 4)] == ["n0", "n1", "n2", "n3"]   # v3: 6자리 이하면 brief 몫 0
    assert [g["id"] for g in main.pick_for_detail(labeled[3:], 3)] == ["n3", "b0", "b1"]   # 일반 글이 모자라면 brief로 채움
