"""v7 — 수집기가 본문을 직접 받는 매체(한국섬유신문). 픽스처는 실제 페이지 구조에 지어낸 문장을 넣은 것."""
import gzip
import io
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from collector import article, detail, http, main
from collector import http as chttp
from collector.sources import gnews, krsite
from collector.sources.base import Context, raw
from collector.store import dedupe_candidates
from tests.test_pipeline import DETAIL, FakeClient, detail_calls_of, label_all, msg

PAGE = (Path(__file__).parent / "fixtures" / "kt_article.html").read_text(encoding="utf-8")
URL = "https://www.ktnews.com/news/articleView.html?idxno=1"
NOW = datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc)


class Resp(io.BytesIO):
    def read1(self, n=-1):
        return self.read(n)


class Opener:
    """준비한 응답을 차례로 준다. 예외면 던진다."""
    def __init__(self, *answers):
        self.answers, self.reqs = list(answers), []

    def open(self, req, timeout=None):
        self.reqs.append(req)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return Resp(a)


def herr(code):
    return urllib.error.HTTPError(URL, code, "x", {}, None)


def page(*answers, **kw):
    op = Opener(*answers)
    return op, lambda: http.get_page(URL, opener=op, sleep=lambda s: None, **kw)


# Q1
@pytest.mark.parametrize("to,ok", [("https://www.ktnews.com/a", True), ("https://ktnews.com/a", True),
                                   ("http://www.ktnews.com/a", False), ("http://se-cu.com/ndsoft/error.html", False),
                                   ("https://evil.com/?www.ktnews.com", False)])
def test_redirect_only_inside_same_https_host(to, ok):
    req = urllib.request.Request(URL)
    if ok:
        assert http._SameHost().redirect_request(req, None, 302, "", {}, to).full_url == to
    else:
        with pytest.raises(http.FetchError, match="다른 곳"):
            http._SameHost().redirect_request(req, None, 302, "", {}, to)


def test_redirect_body_not_read_and_followed():
    """실제 소켓으로: 같은 호스트 넘김은 따라가되 넘김 응답의 본문은 기다리지 않는다(https 검사만 시험용으로 우회)."""
    import http.server
    import threading
    import time

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/a":
                self.send_response(302)
                self.send_header("Location", "/b")
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.flush()
                time.sleep(3)
            else:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    class Local(chttp._SameHost):
        def redirect_request(self, req, fp, code, m, headers, newurl):
            base = f"http://127.0.0.1:{srv.server_port}"
            got = super().redirect_request(urllib.request.Request("https://127.0.0.1/a"), fp, code, m, headers, newurl.replace(base, "https://127.0.0.1"))
            return urllib.request.Request(got.full_url.replace("https://127.0.0.1", base))
    t = time.monotonic()
    assert chttp._read_page(f"http://127.0.0.1:{srv.server_port}/a", urllib.request.build_opener(Local), time.monotonic) == b"ok"
    assert time.monotonic() - t < 2.5
    srv.shutdown()


def test_page_limits_and_user_agent():
    op, get = page("안녕".encode())
    assert get() == "안녕" and op.reqs[0].get_header("User-agent") == http.UA
    for body in (b"a" * (http.PAGE_MAX + 1), gzip.compress(b"a" * (http.PAGE_MAX * 3))):
        with pytest.raises(http.FetchError, match="너무 큼"):
            page(body)[1]()
    ticks = iter(range(0, 1000, 20))
    with pytest.raises(http.FetchError, match="30초"):
        page(b"a" * 200000, clock=lambda: next(ticks))[1]()
    with pytest.raises(http.FetchError, match="깨짐"):
        page("한국섬유신문".encode("euc-kr") * 50)[1]()


def test_page_retries_only_temporary_errors():
    assert page(herr(503), b"ok")[1]() == "ok"
    assert page(TimeoutError("t"), b"ok")[1]() == "ok"
    op, get = page(herr(403), b"ok")
    with pytest.raises(http.FetchError, match="HTTP 403"):
        get()
    assert len(op.reqs) == 1
    with pytest.raises(http.FetchError, match="HTTP 503"):
        page(herr(503), herr(503))[1]()


def test_cut_connection_is_not_a_full_page():
    class Cut(Resp):
        length = 50                       # Content-Length보다 50바이트 덜 받고 끊김
    class Op(Opener):
        def open(self, req, timeout=None):
            self.reqs.append(req)
            return self.answers.pop(0)
    get = lambda *a: http.get_page(URL, opener=Op(*a), sleep=lambda s: None)
    assert get(Cut(b"half"), Resp(b"whole")) == "whole"
    with pytest.raises(http.FetchError, match="IncompleteRead"):
        get(Cut(b"half"), Cut(b"half"))
    with pytest.raises(http.FetchError, match="잘림"):
        get(Resp(gzip.compress(PAGE.encode())[:-200]))


# Q2
def test_inline_tags_do_not_split_numbers():
    body = "가" * 100 + " 매출 1,2<span>34</span>억<br>다음"
    assert article.extract(f'<div id="x">{body}</div>', "x").endswith("매출 1,234억 다음")


def test_extract_body_only():
    text = article.extract(PAGE, "article-view-content-div")
    assert text.startswith("첫 문단입니다.") and text.endswith("계획이라고 전했다.")
    assert "‘시험 공장’" in text and "12억원" in text
    for junk in ("스크립트", "광고", "태그글자", "저작권", "기자 소개", "관련 기사", "사진 설명"):
        assert junk not in text
    for bad in ("<p>없음</p>", '<div id="article-view-content-div">짧음</div>'):
        with pytest.raises(http.FetchError, match="본문 칸"):
            article.extract(bad, "article-view-content-div")


def test_unclosed_body_is_not_a_full_article():
    with pytest.raises(http.FetchError, match="끊김"):
        article.extract(PAGE[:PAGE.index("마지막 문단")], "article-view-content-div")


def test_unclosed_figure_is_not_a_full_article():
    with pytest.raises(http.FetchError, match="끊김"):
        article.extract('<div id="x"><p>' + "가" * 200 + "</p><figure><img><p>문단2</p></div>", "x")


def test_only_listed_host_is_direct():
    assert article.direct(URL)
    for u in ("https://wwd.com/a", "http://www.ktnews.com/a", "https://www.ktnews.com.evil.com/a"):
        assert not article.direct(u)


def web(monkeypatch, robots="User-agent: *\nDisallow: /admin/", body=PAGE):
    calls = []

    def get_page(url, **kw):
        calls.append(url)
        got = robots if url.endswith("/robots.txt") else body
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(http, "get_page", get_page)
    return calls


@pytest.mark.parametrize("robots", [
    *(f"User-agent: {b}\nDisallow: /" for b in ("fashion-trend-news", "ClaudeBot", "Claude-User", "Claude-SearchBot", "anthropic-ai", "*")),
    *(f"User-agent: *\n{r}" for r in ("Disallow: /*", "Disallow: *", "Disallow: /news/*.html", "Allow: /\nDisallow: /news/")),
    "\ufeffUser-agent: *\nDisallow: /", "\n<!DOCTYPE html><title>403</title>", http.FetchError("HTTP 403 x"), http.FetchError("HTTP 410 x"), http.FetchError("다른 곳으로 넘겨서")])
def test_robots_refusal_means_no_article_request(monkeypatch, robots):
    calls = web(monkeypatch, robots)
    with pytest.raises(http.FetchError, match="robots"):
        article.Reader().read(URL)
    assert calls == ["https://www.ktnews.com/robots.txt"]


def test_missing_robots_means_no_rules(monkeypatch):
    web(monkeypatch, http.FetchError("HTTP 404 https://x"))
    assert article.Reader().read(URL).startswith("첫 문단")


# Q3
def item(id_="ktnews-1", url=URL, **kw):
    return raw(id=id_, title="제목", url=url, source="feed", region="kr", outlet="한국섬유신문", excerpt="RSS 요약이다.") | \
        {"cat": "brand", "headline": "헤드라인", "tag": "t"} | kw


def test_given_body_no_tool_and_saved_as_full(monkeypatch):
    web(monkeypatch)
    c = FakeClient()
    out = detail.write(item(), c)
    prompt = c.calls[0]["messages"][0]["content"]
    assert "tools" not in c.calls[0] and "web_fetch" not in prompt
    assert "공개된 본문: 첫 문단입니다." in prompt and "RSS 요약이다." in prompt   # 600자 미만이어도 본문
    assert not out.get("brief") and len(out["detail"]["points"]) == 3


def test_long_body_cut_mark(monkeypatch):
    for n, cut in ((8000, False), (13000, True)):
        web(monkeypatch, body=f'<div id="article-view-content-div">{"가" * n}</div>')
        c = FakeClient()
        detail.write(item(), c)
        assert (("가" + " …(여기서 잘림)") in c.calls[0]["messages"][0]["content"]) is cut


def test_unread_body_is_brief_whatever_model_says(monkeypatch, caplog):
    web(monkeypatch, body=http.FetchError("HTTP 500 x"))
    c = FakeClient()                                     # 모델은 access=full, 핵심 3개로 답한다
    out = detail.write(item(), c)
    assert out["brief"] is True and len(out["detail"]["points"]) == 1 and "tools" not in c.calls[0]
    assert "HTTP 500" in caplog.text
    c = FakeClient()
    ok, errors, thin, failed = detail.write_all([item(replaces="old")], c)
    assert (ok, thin, failed) == ([], [], ["ktnews-1"]) and not c.calls        # 대체하려던 글은 다음 회차에 다시


def test_robots_requested_once_for_parallel_items(monkeypatch):
    calls = web(monkeypatch)
    ok, *_ = detail.write_all([item(f"ktnews-{i}", f"{URL}{i}") for i in range(4)], FakeClient())
    assert len(ok) == 4 and sum(u.endswith("robots.txt") for u in calls) == 1


def test_other_outlets_still_use_web_fetch(monkeypatch):
    calls = web(monkeypatch)
    c = FakeClient()
    detail.write(item(url="https://wwd.com/a"), c)
    assert c.calls[0]["tools"][0]["allowed_domains"] == ["wwd.com", "www.wwd.com"]
    assert "web_fetch로 읽고" in c.calls[0]["messages"][0]["content"] and not calls


def test_body_never_saved(monkeypatch, tmp_path):
    web(monkeypatch)

    class Src:
        @staticmethod
        def fetch(ctx):
            return [raw(id="ktnews-1", title="제목", url=URL, source="feed", region="kr", outlet="한국섬유신문")]
    main.run(NOW, tmp_path, FakeClient(label_all()), [("feeds", Src)])
    saved = (tmp_path / "items.json").read_text(encoding="utf-8")
    assert json.loads(saved)["items"][0]["id"] == "ktnews-1" and "brief" not in json.loads(saved)["items"][0]
    assert "첫 문단입니다" not in "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())


# Q4
def queried(monkeypatch, ctx, fail=False):
    urls = []

    def get_text(url, **kw):
        urls.append(url)
        if fail:
            raise http.FetchError("down")
        return "<rss><channel></channel></rss>"
    monkeypatch.setattr(http, "get_text", get_text)
    gnews.fetch(ctx)
    return urls


def test_google_news_only_when_direct_failed(monkeypatch):
    ctx = Context(now=NOW, notes={"direct_ok": {"어패럴뉴스"}})
    urls = queried(monkeypatch, ctx)
    assert len(urls) == len(gnews.QUERIES) - 1 and not any("apparelnews" in u for u in urls)
    assert "어패럴뉴스" not in ctx.notes["outlets"]["gnews"]
    assert sum("apparelnews" in u for u in queried(monkeypatch, Context(now=NOW))) == 1
    with pytest.raises(http.FetchError):                 # 돌린 질의가 모두 실패하면 매체 묶음 오류
        queried(monkeypatch, Context(now=NOW, notes={"direct_ok": {"어패럴뉴스"}}), fail=True)


HOME = "".join(f'<a href="/news/news_view/?cat=C&idx={i}">' for i in range(100, 120))
GOOD = '<meta property="og:title" content="제목"><script>{"datePublished":"2026-12-28T09:00:00+09:00"}</script>'


def apparel(monkeypatch, home=HOME, art=lambda n: GOOD, known=()):
    calls = []

    def get_text(url, **kw):
        if url.endswith("robots.txt"):
            return "User-agent: *\nDisallow: /common/"
        if url.endswith(".kr/"):
            return home
        calls.append(url)
        got = art(int(url.split("=")[-1]))
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(http, "get_text", get_text)
    monkeypatch.setattr(krsite, "SITES", (krsite.APPAREL, krsite.Site("x", "다른곳", "https://x.kr", "https://x.kr/", lambda d: [("1", "https://x.kr/?i=1")], krsite._date_jsonld)))
    ctx = Context(now=NOW, known_ids=set(known))
    krsite.fetch(ctx)
    return "어패럴뉴스" in ctx.notes.get("direct_ok", ()), [c for c in calls if "apparel" in c], ctx.notes["outlets"]["krsite"]["어패럴뉴스"]


def test_apparel_failure_rules(monkeypatch):
    assert apparel(monkeypatch)[0]
    known = [f"kr-apparel-{i}" for i in range(100, 120)]
    assert apparel(monkeypatch, known=known) == (True, [], {"fetched": 0})            # 새 글이 없는 회차는 실패가 아님
    assert apparel(monkeypatch, known=known[:-1], art=lambda n: "<html>")[0]           # 못 쓴 기사 1건뿐이면 정상
    ok, _, row = apparel(monkeypatch, home="<html>차단 안내</html>")
    assert not ok and "링크" in row["error"]
    for bad, limit in (("<html>안내</html>", krsite.BLANK_LIMIT), (http.FetchError("timed out"), krsite.FAIL_LIMIT), (ValueError("끊김"), krsite.FAIL_LIMIT)):
        ok, calls, row = apparel(monkeypatch, art=lambda n: bad)
        assert not ok and len(calls) == limit and "error" in row
    ok, calls, _ = apparel(monkeypatch, art=lambda n: "<html>" if n > 116 else GOOD)      # 날짜 없는 글 3건이 맨 위에 남아 있어도
    assert ok and len(calls) == 3 + krsite.PER_SITE
    ok, calls, _ = apparel(monkeypatch, art=lambda n: GOOD if n < 115 else http.FetchError("HTTP 404 x"))
    assert ok and len(calls) == 5 + krsite.PER_SITE                                    # 지워진 글은 세지 않음


def test_blocked_run_falls_back_to_google_news(monkeypatch):
    """krsite → gnews를 한 회차처럼 잇는다."""
    for down in (False, True):
        asked = []

        def get_text(url, **kw):
            if "news.google" in url:
                asked.append(url)
                return "<rss><channel></channel></rss>"
            if down and "apparelnews" in url:
                raise http.FetchError("timed out")
            return "User-agent: *\nDisallow: /admin/" if url.endswith("robots.txt") else HOME if url.endswith(".kr/") else GOOD
        monkeypatch.setattr(http, "get_text", get_text)
        monkeypatch.setattr(krsite, "SITES", (krsite.APPAREL, krsite.Site("x", "다른곳", "https://x.kr", "https://x.kr/", lambda d: [("1", "https://x.kr/a")], krsite._date_jsonld)))
        ctx = Context(now=NOW)
        krsite.fetch(ctx), gnews.fetch(ctx)
        assert any("apparelnews" in u for u in asked) is down


def test_krsite_robots_html_rejected(monkeypatch):
    monkeypatch.setattr(http, "get_text", lambda url, **kw: "<html>차단</html>")
    with pytest.raises(http.FetchError, match="HTML"):
        krsite.robots_for(krsite.APPAREL)


def test_same_story_across_direct_and_google_news():
    def it(id_, source, title="‘무신사’, 새 매장", outlet="어패럴뉴스", brief=False):
        return raw(id=id_, title=title, url=f"https://a.kr/{id_}", source=source, region="kr", outlet=outlet, brief=brief)
    full, brief = it("k1", "krsite"), it("g1", "gnews", "'무신사' 새 매장", brief=True)
    assert dedupe_candidates([brief], [full]) == []
    assert dedupe_candidates([full], [brief]) == [full]              # 원문을 읽을 글은 brief를 대체할 수 있게 남긴다
    assert dedupe_candidates([it("k2", "krsite")], [full]) != []     # 같은 source의 되풀이 제목("[인사]")은 그대로
    assert dedupe_candidates([it("g2", "gnews", outlet="딴곳", brief=True)], [full]) != []
