"""표준 라이브러리 HTTP 도우미 — 타임아웃, 지수 백오프 재시도."""
from __future__ import annotations

import gzip
import http.client
import time
import urllib.error
import urllib.request
import zlib
from urllib.parse import urlparse

# 이름에 "collector"가 들어가면 한국섬유신문 RSS가 403 페이지를 준다(2026-11-13 확인, 사용자 결정으로 이름만 바꿈).
# 브라우저로 위장하지 않고 우리 이름·연락 주소는 그대로 밝힌다.
UA = "fashion-trend-news/1.0 (+https://github.com/js87ahnx-droid)"
RETRY_STATUS = {429, 500, 502, 503, 504}


class FetchError(Exception):
    pass


def get(url: str, *, headers: dict | None = None, timeout: float = 15, retries: int = 3, sleep=time.sleep) -> bytes:
    hdrs = {"User-Agent": UA, "Accept-Encoding": "identity"}
    hdrs.update(headers or {})
    delay = 1.0
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=timeout) as r:
                body = r.read()
            try:
                return ungzip(body)
            except (OSError, EOFError, ValueError) as e:   # 잘린 gzip(BadGzipFile·zlib.error 포함)
                raise FetchError(f"gzip 풀기 실패 {url}: {e}") from e
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS or attempt == retries - 1:
                raise FetchError(f"HTTP {e.code} {url}") from e
            retry_after = e.headers.get("Retry-After") if e.headers else None
            wait = float(retry_after) if retry_after and retry_after.isdigit() else delay
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == retries - 1:
                raise FetchError(f"{type(e).__name__} {url}: {e}") from e
            wait = delay
        sleep(min(wait, 30))
        delay *= 2
    raise FetchError(f"재시도 소진 {url}")


GZIP_MAGIC = bytes([0x1F, 0x8B])


def ungzip(body: bytes) -> bytes:
    """gzip 머리(1f 8b)로 시작하면 푼다. 아이즈매거진 뉴스 사이트맵(.xml.gz)은 파일 자체가 gzip인데 서버가
    Accept-Encoding: identity에도 Content-Encoding: gzip을 붙여 두 겹일 수 있어 최대 2번 푼다(2026-11-15 확인)."""
    for _ in range(2):
        if body[:2] != GZIP_MAGIC:
            break
        body = gzip.decompress(body)
    return body


def robots_lines(text: str) -> list[str]:
    """robots.txt 글 → 줄 목록. HTML(차단·안내 페이지)이면 규칙이 없다고 읽히지 않게 오류로 본다."""
    text = text.lstrip("\ufeff \r\n\t")      # BOM이 남으면 첫 규칙이 무시된다
    if text.startswith("<"):
        raise FetchError("robots.txt 대신 HTML이 옴(차단 페이지일 수 있음)")
    return text.splitlines()


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


class _SameHost(urllib.request.HTTPRedirectHandler):
    """https로 같은 호스트(www 유무는 같게 봄) 안에서만 따라간다 — 다른 사이트로 넘기면 멈춘다(v5 보안 제한)."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://") or _host(newurl) != _host(req.full_url):
            raise FetchError(f"다른 곳으로 넘겨서 열지 않음 {req.full_url} → {newurl[:100]}")
        if fp:
            fp.close()      # 표준 처리기가 넘김 응답의 본문을 상한 없이 끝까지 읽지 않게
        return super().redirect_request(req, fp, code, msg, headers, newurl)


PAGE_MAX = 2_000_000    # 바이트, 압축을 푼 뒤
PAGE_SECONDS = 30       # 한 번 시도의 총시간(소켓 대기는 최대 10초)


def _read_page(url: str, opener, clock) -> bytes:
    start = clock()
    with opener.open(urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"}), timeout=10) as r:
        body = b""
        while chunk := r.read1(65536):
            body += chunk
            if len(body) > PAGE_MAX:
                raise FetchError(f"페이지가 너무 큼 {url}")
            if clock() - start > PAGE_SECONDS:
                raise FetchError(f"{PAGE_SECONDS}초 안에 다 못 받음 {url}")
        if getattr(r, "length", None):      # read1은 Content-Length보다 덜 받고 끊겨도 조용히 끝난다
            raise http.client.IncompleteRead(body, r.length)
    if body[:2] == GZIP_MAGIC:
        z = zlib.decompressobj(31)
        body = z.decompress(body, PAGE_MAX + 1)
        if len(body) > PAGE_MAX:
            raise FetchError(f"페이지가 너무 큼 {url}")
        if not z.eof:
            raise FetchError(f"압축이 중간에 잘림 {url}")
    return body


def get_page(url: str, *, opener=None, clock=time.monotonic, sleep=time.sleep) -> str:
    """기사 페이지 하나를 글자로. 같은 호스트만, 크기·시간 상한 안에서. 일시 오류만 한 번 더 시도한다. 실패는 모두 FetchError."""
    if not url.startswith("https://"):
        raise FetchError(f"https 주소가 아님 {url}")
    opener = opener or urllib.request.build_opener(_SameHost)
    for attempt in range(2):
        try:
            body = _read_page(url, opener, clock)
            break
        except FetchError:
            raise
        except urllib.error.HTTPError as e:
            err, again = f"HTTP {e.code} {url}", e.code in RETRY_STATUS
        except (OSError, http.client.HTTPException) as e:    # 시간 초과·연결 끊김
            err, again = f"{type(e).__name__} {url}: {e}", True
        except (zlib.error, ValueError) as e:
            err, again = f"{type(e).__name__} {url}: {e}", False
        if not again or attempt:
            raise FetchError(err)
        sleep(2)
    text = body.decode("utf-8", errors="replace")
    if text.count("\ufffd") * 100 > len(text):
        raise FetchError(f"글자가 깨짐(utf-8이 아님) {url}")
    return text


def get_text(url: str, **kw) -> str:
    return get(url, **kw).decode("utf-8", errors="replace")
