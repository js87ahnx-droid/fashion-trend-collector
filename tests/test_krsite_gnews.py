"""S3 — 국내 산업지 직접 읽기(krsite)·구글 뉴스(gnews). 픽스처는 2026-11-13 받은 실제 응답을 줄인 것."""
import gzip
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

import pytest

from collector import http
from collector.sources import gnews, krsite
from collector.sources.base import Context

FX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 13, 1, 0, tzinfo=timezone.utc)
SITE = {s.key: s for s in krsite.SITES}
ALL_SITES = krsite.SITES


def read(name):
    return (FX / name).read_text(encoding="utf-8")


def fake_web(calls, robots=None, article=None):
    """주소별로 픽스처를 돌려준다. 요청한 주소를 calls에 남긴다."""
    def get_text(url, **kw):
        calls.append(url)
        host = {"apparelnews": "apparel", "fashionn": "fashionn", "fashionbiz": "fashionbiz", "eyesmag": "eyesmag"}
        key = next((v for k, v in host.items() if k in url), None)
        if url.endswith("/robots.txt"):
            return robots or read(f"kr_{key}_robots.txt")
        if url == "https://www.apparelnews.co.kr/":
            return read("kr_apparel_list.html")
        if url == "https://www.fashionn.com/":
            return read("kr_fashionn_list.html")
        if url.endswith("server-sitemap.xml"):
            return read("kr_fashionbiz_sitemap.xml")
        if url.endswith("sitemap-news.xml.gz"):
            return gzip.decompress((FX / "kr_eyesmag_sitemap.xml.gz").read_bytes()).decode("utf-8")
        if key:
            return article or read(f"kr_{key}_article.html")
        raise AssertionError(url)
    return get_text


def test_link_extraction_per_site():
    """S3 AC① — 매체별 링크 추출, cat= 값만 다른 같은 기사는 하나로(같은 id)."""
    ap = krsite._apparel_links(read("kr_apparel_list.html"))
    assert ap[0] == ("228961", "https://www.apparelnews.co.kr/news/news_view/?idx=228961")
    assert len({n for n, _ in ap}) == len(ap)
    dup = '<a href="/news/news_view/?cat=CAT100&idx=5"><a href="/news/news_view/?cat=CAT210&amp;idx=5">'
    assert krsite._apparel_links(dup) == [("5", "https://www.apparelnews.co.kr/news/news_view/?idx=5")]
    fn = krsite._fashionn_links(read("kr_fashionn_list.html"))
    assert fn[0] == ("63146", "https://www.fashionn.com/board/read_new.php?table=1003&number=63146")
    assert not any("table=1023" in u or "table=1024" in u for _, u in fn)      # 스타패션·인스타일 제외
    assert "number=63145" not in " ".join(u for _, u in fn)                     # 1024 게시판 글
    fb = krsite._fashionbiz_links(read("kr_fashionbiz_sitemap.xml"))
    assert fb[0] == ("231062", "https://fashionbiz.co.kr/article/231062")
    assert all(u.startswith("https://") for _, u in ap + fn + fb)


def test_meta_and_dates_from_real_pages():
    """S3 AC① — og 메타·게시일. 날짜만 있으면 KST 0시."""
    ap = read("kr_apparel_article.html")
    assert krsite.meta(ap, "og:title").startswith("美 아동복 전문")
    assert krsite._date_jsonld(ap, {}) == datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc)
    assert krsite._date_dc(read("kr_fashionn_article.html"), {}) == datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc)
    dates = krsite._fashionbiz_sitemap_dates(read("kr_fashionbiz_sitemap.xml"))
    assert krsite._date(dates["231061"]) == datetime(2026, 11, 12, 8, 40, tzinfo=timezone.utc)


def test_fetch_site_ids_https_and_og_url_ignored(monkeypatch):
    """S3 AC① — 저장 주소는 받아 온 https 주소(어패럴뉴스 og:url이 http여도), id는 kr-매체-번호."""
    page = read("kr_apparel_article.html")
    assert 'og:url' in page
    page = page.replace("https://www.apparelnews.co.kr/news/news_view/", "http://www.apparelnews.co.kr/news/news_view/")
    monkeypatch.setattr(http, "get_text", fake_web([], article=page))
    got = krsite.fetch_site(SITE["apparel"], Context(now=NOW))
    assert len(got) == krsite.PER_SITE
    r = got[0]
    assert r["id"] == "kr-apparel-228961" and r["url"] == "https://www.apparelnews.co.kr/news/news_view/?idx=228961"
    assert (r["source"], r["region"], r["outlet"], r["brief"]) == ("krsite", "kr", "어패럴뉴스", False)
    assert r["excerpt"].startswith("미국의 대표적인 아동복")


def test_known_ids_skip_page_fetch(monkeypatch):
    """S3 AC① — 이미 아는 글은 기사 페이지를 받지 않는다."""
    calls = []
    monkeypatch.setattr(http, "get_text", fake_web(calls))
    known = {f"kr-apparel-{n}" for n, _ in krsite._apparel_links(read("kr_apparel_list.html"))}
    assert krsite.fetch_site(SITE["apparel"], Context(now=NOW, known_ids=known)) == []
    assert not any("news_view" in c for c in calls)


def test_old_or_undated_articles_dropped(monkeypatch):
    """S3 AC① — 48시간 넘은 글·게시일 못 찾은 글 버림."""
    calls = []
    monkeypatch.setattr(http, "get_text", fake_web(calls))
    later = datetime(2026, 11, 15, 1, 0, tzinfo=timezone.utc)          # 기사(11-12 KST) 기준 48시간 넘음
    assert krsite.fetch_site(SITE["apparel"], Context(now=later)) == []
    assert sum("news_view" in c for c in calls) == 1                     # 첫 글이 오래됐으면 더 받지 않음
    undated = read("kr_apparel_article.html").replace("datePublished", "dateX")
    monkeypatch.setattr(http, "get_text", fake_web([], article=undated))
    with pytest.raises(http.FetchError, match="기사를 못 읽음"):            # v7 — 여러 건을 못 쓰면 매체 오류
        krsite.fetch_site(SITE["apparel"], Context(now=NOW))


def test_fashionbiz_uses_sitemap_date_and_skips_old_without_fetching(monkeypatch):
    calls = []
    monkeypatch.setattr(http, "get_text", fake_web(calls))
    got = krsite.fetch_site(SITE["fashionbiz"], Context(now=NOW))
    assert [r["id"] for r in got][:2] == ["kr-fashionbiz-231062", "kr-fashionbiz-231061"]
    assert got[0]["title"].startswith("스킨케어 뷰티 브랜드 바바코")
    calls.clear()
    assert krsite.fetch_site(SITE["fashionbiz"], Context(now=datetime(2026, 11, 20, tzinfo=timezone.utc))) == []
    assert not any("/article/" in c for c in calls)


def test_robots_disallowed_paths_not_fetched(monkeypatch):
    """S3 AC① — robots.txt에서 막힌 경로는 읽지 않는다."""
    calls = []
    monkeypatch.setattr(http, "get_text", fake_web(calls, robots="User-agent: *\nDisallow: /news/news_view/\n"))
    with pytest.raises(http.FetchError, match="기사 주소를 막음"):
        krsite.fetch_site(SITE["apparel"], Context(now=NOW))
    assert not any("news_view" in c for c in calls)
    monkeypatch.setattr(http, "get_text", fake_web([], robots="User-agent: *\nDisallow: /\n"))
    with pytest.raises(http.FetchError, match="robots"):
        krsite.fetch_site(SITE["apparel"], Context(now=NOW))


def test_krsite_failure_isolated_and_outlets(monkeypatch):
    web = fake_web([])

    def flaky(url, **kw):
        if url == "https://www.fashionn.com/":
            raise http.FetchError("HTTP 503")
        return web(url, **kw)

    monkeypatch.setattr(http, "get_text", flaky)
    monkeypatch.setattr(krsite, "SITES", ALL_SITES)
    ctx = Context(now=NOW)
    out = krsite.fetch(ctx)
    got = ctx.notes["outlets"]["krsite"]
    assert set(got) == {"어패럴뉴스", "패션엔", "패션비즈", "아이즈매거진"}
    assert got["패션엔"]["fetched"] == 0 and "503" in got["패션엔"]["error"]
    assert {r["outlet"] for r in out} == {"어패럴뉴스", "패션비즈", "아이즈매거진"}
    assert "before_filter" not in got["패션비즈"] and "before_filter" not in got["어패럴뉴스"]   # E2 ⑤-3


# --- gnews ---

def test_split_title_only_matching_tail():
    """S3 AC② — 꼬리가 <source>와 같을 때만 뗀다."""
    assert gnews.split_title("Burberry - A Turnaround - The Business of Fashion", "The Business of Fashion") == "Burberry - A Turnaround"
    assert gnews.split_title("Burberry - A Turnaround", "The Business of Fashion") == "Burberry - A Turnaround"
    assert gnews.split_title("Title - Vogue", "") == "Title - Vogue"


def test_gnews_fixture_all_brief_and_48h(monkeypatch):
    """S3 AC② — 같은 guid → 같은 id, 48시간 넘은 글 버림, 모두 brief. 회차당 요청 1회(BoF)."""
    calls = []
    bof = gnews.QUERIES[0]
    monkeypatch.setattr(http, "get_text", lambda url, **kw: calls.append(url) or read("gnews_bof.xml"))
    ctx = Context(now=NOW)
    got = gnews.fetch_query(bof, ctx)
    assert len(calls) == 1 and "site:businessoffashion.com" in unquote(calls[0]) and "hl=en-US" in calls[0]
    titles = [r["title"] for r in got]
    assert titles[0] == "In Fashion’s Holiday Campaigns, the Medium Is the Message"
    assert "Tech Mode" not in titles and "paris-fashion-week" not in titles   # 2월·2021년 글
    assert len(got) == bof.per_query
    assert all(r["brief"] is True and r["region"] == "global" and r["outlet"] == "The Business of Fashion"
               and r["source"] == "gnews" and r["id"].startswith("gnews-") and len(r["id"]) == 16 for r in got)
    again = gnews.fetch_query(bof, Context(now=NOW))
    assert [r["id"] for r in again] == [r["id"] for r in got]



# --- S9 리뷰 반영 ---

def test_one_article_failure_keeps_rest_of_site(monkeypatch):
    """기사 하나가 404여도 그 매체의 다른 글은 남고, 실패는 상태 메모로."""
    web = fake_web([])
    first = krsite._apparel_links(read("kr_apparel_list.html"))[0][1]

    def flaky(url, **kw):
        if url == first:
            raise http.FetchError(f"HTTP 404 {url}")
        return web(url, **kw)

    monkeypatch.setattr(http, "get_text", flaky)
    monkeypatch.setattr(krsite, "SITES", ALL_SITES)
    ctx = Context(now=NOW)
    out = krsite.fetch(ctx)
    ap = [r for r in out if r["outlet"] == "어패럴뉴스"]
    assert len(ap) == krsite.PER_SITE and all(r["url"] != first for r in ap)
    assert any("404" in n for n in ctx.notes["krsite"])


@pytest.mark.parametrize("err,blocked", [("HTTP 404 x", False), ("HTTP 403 x", True), ("HTTP 503 x", True),
                                         ("TimeoutError x", True)])
def test_robots_unreachable_is_conservative(monkeypatch, err, blocked):
    """robots.txt가 없으면(404) 허용, 못 받으면(403·5xx·시간 초과) 그 회차는 읽지 않음."""
    web = fake_web([])

    def get_text(url, **kw):
        if url.endswith("/robots.txt"):
            raise http.FetchError(err)
        return web(url, **kw)

    monkeypatch.setattr(http, "get_text", get_text)
    if blocked:
        with pytest.raises(http.FetchError, match="robots.txt를 못 받아"):
            krsite.fetch_site(SITE["apparel"], Context(now=NOW))
    else:
        assert len(krsite.fetch_site(SITE["apparel"], Context(now=NOW))) == krsite.PER_SITE



# --- 프랑스·이탈리아 (구글 뉴스) ---

EU_NOW = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc)
APPAREL_NOW = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
EU_FIX = {"fr.fashionnetwork.com": "gnews_fn_fr.xml", "lesechos.fr": "gnews_lesechos.xml", "it.fashionnetwork.com": "gnews_fn_it.xml",
          "businessoffashion.com": "gnews_bof.xml", "apparelnews.co.kr": "gnews_apparel.xml"}


def test_eu_queries_language_outlet_and_title_tail(monkeypatch):
    calls = []

    def get_text(url, **kw):
        calls.append(url)
        return read(next(v for k, v in EU_FIX.items() if k in unquote(url)))

    monkeypatch.setattr(http, "get_text", get_text)
    ctx = Context(now=EU_NOW)
    got = gnews.fetch(ctx)
    assert len(calls) == len(gnews.QUERIES) == 5
    assert any("hl=fr&gl=FR&ceid=FR:fr" in c for c in calls) and any("hl=it&gl=IT&ceid=IT:it" in c for c in calls)
    by = {}
    for r in got:
        by.setdefault(r["outlet"], []).append(r)
    assert set(ctx.notes["outlets"]["gnews"]) == {q.outlet for q in gnews.QUERIES}
    fr = by["FashionNetwork (FR)"]
    assert fr[0]["title"] == "Frasers : jeu de chaises musicales à la direction"        # ' - FashionNetwork France' 꼬리 뗌
    assert len(fr) <= 4 and len(by.get("Les Echos (FR)", [])) <= 3
    assert all(r["brief"] is True and r["region"] == ("kr" if r["outlet"] == "어패럴뉴스" else "global") for r in got)



def test_apparelnews_via_google_news_is_korean_brief(monkeypatch):
    """어패럴뉴스 직접 읽기가 막힌 회차의 예비 — 구글 뉴스(한국어판)로 제목만 — 국내(kr)·원문 미확인, 꼬리 ' - 어패럴뉴스' 뗌."""
    calls = []
    q = next(q for q in gnews.QUERIES if q.outlet == "어패럴뉴스")
    monkeypatch.setattr(http, "get_text", lambda url, **kw: calls.append(url) or read("gnews_apparel.xml"))
    got = gnews.fetch_query(q, Context(now=APPAREL_NOW))
    assert "hl=ko&gl=KR&ceid=KR:ko" in calls[0] and "site:apparelnews.co.kr" in unquote(calls[0])
    assert got and all(r["region"] == "kr" and r["brief"] is True and r["outlet"] == "어패럴뉴스" for r in got)
    assert not any(r["title"].endswith("어패럴뉴스") for r in got)
    assert krsite.APPAREL in krsite.SITES                                       # 평소엔 직접 읽는다(v7)


# --- v2 E2: 아이즈매거진(뉴스 사이트맵, 스타일 필터) ---

E_NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)   # 픽스처(11-13 15:32 ~ 11-15 09:55)보다 뒤
E_SITEMAP = "https://www.eyesmag.com/sitemap/sitemap-news.xml.gz"
E_KEEP = "https://www.eyesmag.com/posts/165641/roah-cp-company-first-collection"   # "로아 x C.P. 컴퍼니, 첫 협업 컬렉션 공개"


def eyes_web(calls, sitemap=None, fail=()):
    """http.get(바이트) 수준 가짜 — gzip 풀기 경로까지 지나가게 사이트맵은 .gz 바이트 그대로 준다."""
    def get(url, **kw):
        calls.append(url)
        if url in fail:
            raise http.FetchError(f"HTTP 404 {url}")
        if url.endswith("/robots.txt"):
            return read("kr_eyesmag_robots.txt").encode()
        if url == E_SITEMAP:
            body = sitemap if sitemap is not None else (FX / "kr_eyesmag_sitemap.xml.gz").read_bytes()
            return http.ungzip(body)
        if url.startswith("https://www.eyesmag.com/posts/"):
            return read("kr_eyesmag_article.html").encode()
        raise AssertionError(url)
    return get


def sitemap_xml(entries):
    rows = "".join(
        f"<url><loc>{u}</loc><news:news><news:publication_date>{d}</news:publication_date>"
        f"<news:title>{t}</news:title></news:news></url>" for u, t, d in entries)
    return ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            f'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">{rows}</urlset>')


def test_ungzip_one_or_two_layers_and_plain():
    """E2 ① gzip 한 겹·두 겹 풀기, gzip 아니면 그대로."""
    raw_ = b"<urlset/>"
    assert http.ungzip(gzip.compress(raw_)) == raw_
    assert http.ungzip(gzip.compress(gzip.compress(raw_))) == raw_
    assert http.ungzip(raw_) == raw_


def test_truncated_gzip_is_fetch_error(monkeypatch):
    """E5 리뷰 — 잘린 gzip은 FetchError로(사이트 단위 오류 메모에 알아볼 수 있게)."""
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return gzip.compress(b"<urlset>" * 100)[:30]

    monkeypatch.setattr(http.urllib.request, "urlopen", lambda req, timeout=None: Resp())
    with pytest.raises(http.FetchError, match="gzip"):
        http.get(E_SITEMAP)


def test_get_ungzips_real_response(monkeypatch):
    """E2 ① 실제 urlopen 응답이 gzip 바이트여도 http.get이 풀어서 돌려준다."""
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return (FX / "kr_eyesmag_sitemap.xml.gz").read_bytes()

    monkeypatch.setattr(http.urllib.request, "urlopen", lambda req, timeout=None: Resp())
    assert http.get_text(E_SITEMAP).startswith("<?xml")


def test_eyesmag_fixture_fields_and_filter(monkeypatch):
    """E2 ② 필드 / ③ 필터에 걸린 글은 기사 페이지를 받지 않음 / ④ before_filter."""
    calls = []
    monkeypatch.setattr(http, "get", eyes_web(calls))
    ctx = Context(now=E_NOW)
    out = krsite.fetch_site(krsite.EYESMAG, ctx)
    assert [r["url"] for r in out] == [E_KEEP]
    r = out[0]
    assert r["id"] == "kr-eyesmag-165641" and r["title"] == "로아 x C.P. 컴퍼니, 첫 협업 컬렉션 공개"
    assert r["region"] == "kr" and r["outlet"] == "아이즈매거진" and r["source"] == "krsite" and r["brief"] is False
    assert r["published_at"].startswith("2026-11-14T04:35") and r["excerpt"] == "4가지 제품"
    articles = [u for u in calls if "/posts/" in u]
    assert articles == [E_KEEP]                                   # 세일·발매 정보·셀럽 글은 페이지를 받지 않음
    assert ctx.notes["krsite_before_filter"]["아이즈매거진"] == 6   # 48시간 안·모르는 글 전체


def test_eyesmag_known_and_old_not_fetched(monkeypatch):
    """E2 ③ 아는 id·48시간 넘은 글은 기사 페이지를 받지 않고 before_filter에도 안 듦."""
    calls = []
    monkeypatch.setattr(http, "get", eyes_web(calls))
    ctx = Context(now=E_NOW, known_ids={"kr-eyesmag-165641"})
    assert krsite.fetch_site(krsite.EYESMAG, ctx) == []
    assert not [u for u in calls if "/posts/" in u]
    late = Context(now=E_NOW + timedelta(days=3))
    assert krsite.fetch_site(krsite.EYESMAG, late) == []
    assert late.notes["krsite_before_filter"]["아이즈매거진"] == 0


def test_eyesmag_cap_order_failure_and_text(monkeypatch):
    """E2 ⑤ 기사 하나 실패해도 계속, ⑤-2 엔티티·CDATA, ⑤-4 상한 6과 빈자리 채우기, ⑤-5 최신 먼저."""
    base = "https://www.eyesmag.com/posts/{}/a"
    entries = [(base.format(100 + i), f"브랜드{i} x 브랜드 협업 공개", f"2026-11-15T0{i}:00:00.000Z") for i in range(9)]
    xml = sitemap_xml(entries)                                    # 오래된 글부터
    fail = {base.format(108)}                                     # 가장 최신 글의 페이지가 404
    calls = []
    monkeypatch.setattr(http, "get", eyes_web(calls, sitemap=gzip.compress(xml.encode()), fail=fail))
    ctx = Context(now=E_NOW)
    out = krsite.fetch_site(krsite.EYESMAG, ctx)
    nums = [r["id"].rsplit("-", 1)[1] for r in out]
    assert nums == ["107", "106", "105", "104", "103", "102"]     # 최신 먼저, 실패한 108 자리는 다음 글로 채움
    assert base.format(101) not in calls and base.format(100) not in calls   # 상한 뒤는 페이지를 안 받음
    assert any("108" in n and "404" in n for n in ctx.notes["krsite_articles"])
    assert ctx.notes["krsite_before_filter"]["아이즈매거진"] == 9
    entries2 = [(base.format(200), "<![CDATA[A &amp; B x C 협업]]>", "2026-11-15T00:00:00.000Z")]
    monkeypatch.setattr(http, "get", eyes_web([], sitemap=sitemap_xml(entries2).encode()))
    assert krsite.fetch_site(krsite.EYESMAG, Context(now=E_NOW))[0]["title"] == "A & B x C 협업"


def test_eyesmag_non_ascii_url_skipped_not_fatal(monkeypatch):
    """E2 ⑤ ASCII 아닌 주소는 그 글만 건너뜀."""
    entries = [("https://www.eyesmag.com/posts/301/한글-주소", "가 x 나 협업", "2026-11-15T01:00:00.000Z"),
               ("https://www.eyesmag.com/posts/300/ok", "다 x 라 협업", "2026-11-15T00:00:00.000Z")]
    monkeypatch.setattr(http, "get", eyes_web([], sitemap=sitemap_xml(entries).encode()))
    ctx = Context(now=E_NOW)
    out = krsite.fetch_site(krsite.EYESMAG, ctx)
    assert [r["id"] for r in out] == ["kr-eyesmag-300"]
    assert any("301" in n for n in ctx.notes["krsite_articles"])


def test_eyesmag_missing_description_empty_excerpt(monkeypatch):
    """E2 ⑤-2 og:description이 없으면 excerpt 빈 문자열."""
    web = eyes_web([])
    monkeypatch.setattr(http, "get", lambda url, **kw: b"<html></html>" if "/posts/" in url else web(url, **kw))
    out = krsite.fetch_site(krsite.EYESMAG, Context(now=E_NOW))
    assert out and out[0]["excerpt"] == ""


def test_eyesmag_status_has_before_filter(monkeypatch):
    """E2 ④ 상태: 아이즈매거진만 before_filter, 패션엔·패션비즈는 없음. 메모용 임시 키는 남지 않음."""
    web_text = fake_web([])
    eyes = eyes_web([])
    monkeypatch.setattr(http, "get", lambda url, **kw: eyes(url) if "eyesmag" in url else web_text(url).encode())
    ctx = Context(now=E_NOW)
    krsite.fetch(ctx)
    got = ctx.notes["outlets"]["krsite"]
    assert got["아이즈매거진"] == {"fetched": 1, "before_filter": 6}
    assert "before_filter" not in got["패션엔"] and "before_filter" not in got["패션비즈"]
    assert "krsite_before_filter" not in ctx.notes
