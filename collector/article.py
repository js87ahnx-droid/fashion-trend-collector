"""기사 본문을 수집기가 직접 받는 매체 — Claude의 WebFetch만 막고 우리 수집기에는 본문을 주는 곳.

한국섬유신문은 robots.txt로는 막지 않지만 WebFetch를 차단 안내 페이지로 넘긴다(2026-12-28 GitHub 서버에서 확인).
Claude 도구를 막은 것을 알린 뒤 사용자가 이 방식을 골랐다. 다른 매체로 넓히려면 다시 물을 것.
이름·연락처를 밝힌 User-Agent 그대로 쓰고, robots.txt가 우리나 Claude 수집기를 막으면 읽지 않는다. 받은 본문은 저장하지 않는다.
"""
from __future__ import annotations

import re
import threading
import urllib.robotparser
from html.parser import HTMLParser
from urllib.parse import urlparse

from . import http

BODY_ID = {"www.ktnews.com": "article-view-content-div"}   # 호스트 → 본문 칸의 id
SKIP_TAGS = {"script", "style", "figure"}
SKIP_CLASSES = {"tag-group", "view-copyright", "view-editors"}   # 태그 목록·저작권·기자 소개
INLINE = {"span", "b", "strong", "i", "em", "u", "a", "font", "sup", "sub", "mark", "small"}   # 낱말·숫자 가운데에 올 수 있어 띄우지 않는다
ARTICLE_MAX = 12000
ARTICLE_MIN = 100
BOTS = (http.UA, "ClaudeBot", "Claude-User", "Claude-SearchBot", "anthropic-ai")   # 하나라도 막혀 있으면 읽지 않는다


def direct(url: str) -> bool:
    u = urlparse(url)
    return u.scheme == "https" and u.hostname in BODY_ID


class _Body(HTMLParser):
    """id가 맞는 div 안의 글자만 모은다. 닫는 태그가 빠져도 흔들리지 않게 깊이는 같은 태그끼리만 센다."""
    def __init__(self, id_: str):
        super().__init__(convert_charrefs=True)
        self.id, self.depth, self.skip, self.skip_depth, self.parts = id_, 0, "", 0, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if not self.depth:
            self.depth = int(tag == "div" and a.get("id") == self.id)
            return
        if tag == "div":
            self.depth += 1
        if self.skip:
            self.skip_depth += tag == self.skip
        elif tag in SKIP_TAGS or tag == "div" and SKIP_CLASSES & set((a.get("class") or "").split()):
            self.skip, self.skip_depth = tag, 1
        if tag not in INLINE:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag == "div":
            self.depth -= 1
        if self.skip and tag == self.skip:
            self.skip_depth -= 1
            if not self.skip_depth:
                self.skip = ""
        if tag not in INLINE:
            self.parts.append(" ")

    def handle_data(self, data):
        if self.depth and not self.skip:
            self.parts.append(data)


def extract(page: str, id_: str) -> str:
    p = _Body(id_)
    try:
        p.feed(page)
        p.close()
    except (AssertionError, ValueError) as e:       # 이상한 선언(<![foo bar]>)에 html.parser가 내는 오류
        raise http.FetchError(f"HTML을 읽지 못함: {e}") from e
    if p.depth or p.skip:                          # 본문 칸이 닫히기 전에 끝남 — 응답이 끊겼을 수 있어 전체로 보지 않는다
        raise http.FetchError("본문 칸이 끝나기 전에 페이지가 끊김")
    text = re.sub(r"\s+", " ", "".join(p.parts)).strip()
    if len(text) < ARTICLE_MIN:
        raise http.FetchError(f"본문 칸이 없거나 너무 짧음({len(text)}자)")
    return text[:ARTICLE_MAX]


def strict_rules(lines: list[str]) -> list[str]:
    """표준 robotparser는 `*`와 '가장 긴 규칙 우선'을 모른다. 막힌 것을 허용으로 읽지 않게 엄한 쪽으로 바꾼다:
    Disallow는 `*` 앞까지만 남겨 넓게 막고, Allow 줄은 뺀다."""
    out = []
    for line in lines:
        name, _, value = line.split("#")[0].partition(":")
        name, value = name.strip().lower(), value.strip()
        if name == "allow":
            continue
        if name == "disallow" and value:
            line = "Disallow: " + (value.split("*")[0].rstrip("$") or "/")
        out.append(line)
    return out


class Reader:
    """한 회차 동안 쓰는 본문 읽기. robots.txt는 호스트마다 한 번만 받아 여러 글이 나눠 쓴다(실패도 기억)."""
    def __init__(self):
        self._lock = threading.Lock()
        self._robots: dict[str, urllib.robotparser.RobotFileParser | http.FetchError] = {}

    def _rules(self, host: str) -> urllib.robotparser.RobotFileParser:
        with self._lock:
            if host not in self._robots:
                try:
                    self._robots[host] = self._load(host)
                except http.FetchError as e:
                    self._robots[host] = e
            got = self._robots[host]
        if isinstance(got, http.FetchError):
            raise http.FetchError(f"robots.txt를 못 받아 읽지 않음: {got}")
        return got

    @staticmethod
    def _load(host: str) -> urllib.robotparser.RobotFileParser:
        rp = urllib.robotparser.RobotFileParser()
        try:
            text = http.get_page(f"https://{host}/robots.txt")
        except http.FetchError as e:
            if not str(e).startswith("HTTP 404 "):
                raise
            text = ""
        rp.parse(strict_rules(http.robots_lines(text)))
        return rp

    def read(self, url: str) -> str:
        """기사 본문 글자(최대 ARTICLE_MAX자). 못 읽으면 FetchError."""
        host = urlparse(url).hostname
        rules = self._rules(host)
        blocked = [b.split("/")[0] for b in BOTS if not rules.can_fetch(b, url)]
        if blocked:
            raise http.FetchError(f"robots.txt가 막음: {', '.join(blocked)}")
        return extract(http.get_page(url), BODY_ID[host])
