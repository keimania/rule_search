#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
한국거래소 법무포털(https://rule.krx.co.kr) 직접 HTTP 클라이언트.

주요 기능:
- 세션 쿠키 및 Spring Security CSRF 토큰 자동 획득·갱신
- 공개 KRX 규정 전체 카탈로그 조회 (POST /web/regulation/regulationListData.do)
- 규정 본문 HTML 직접 조회 (POST /out/regulation/regulationView.do)
- 제정본부터 최신 개정본까지의 전체 과거 연혁(bookid 목록) 추출 및 정규화
- 동일 시행일 복수 차수(예: 176차·177차) 자동 판별 및 시행예정·센티널 날짜(6666/7777/9999) 안전 처리
"""

from __future__ import annotations

import datetime
import hashlib
import html as html_lib
import re
import time
import unicodedata
from dataclasses import dataclass, field, asdict
from typing import Callable, Dict, List, Optional, Sequence

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://rule.krx.co.kr"
INDEX_URL = f"{BASE_URL}/out/index.do"
MAIN_URL = f"{BASE_URL}/out/regulation/regulationMain.do"
LIST_DATA_URL = f"{BASE_URL}/web/regulation/regulationListData.do"
VIEW_URL = f"{BASE_URL}/out/regulation/regulationView.do"
DOWNLOAD_URL = f"{BASE_URL}/Download.do"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

# 현재 프로젝트 핵심 24개 시장 규정·시행세칙 프리셋
CORE_MARKET_REGULATIONS: List[str] = [
    "유가증권시장 업무규정",
    "유가증권시장 업무규정 시행세칙",
    "유가증권시장 상장규정",
    "유가증권시장 상장규정 시행세칙",
    "유가증권시장 공시규정",
    "유가증권시장 공시규정 시행세칙",
    "코스닥시장 업무규정",
    "코스닥시장 업무규정 시행세칙",
    "코스닥시장 상장규정",
    "코스닥시장 상장규정 시행세칙",
    "코스닥시장 공시규정",
    "코스닥시장 공시규정 시행세칙",
    "코넥스시장 업무규정",
    "코넥스시장 업무규정 시행세칙",
    "코넥스시장 상장규정",
    "코넥스시장 상장규정 시행세칙",
    "코넥스시장 공시규정",
    "코넥스시장 공시규정 시행세칙",
    "파생상품시장 업무규정",
    "파생상품시장 업무규정 시행세칙",
    "증권시장 청산결제 업무규정",
    "증권시장 청산결제 업무규정 시행세칙",
    "시장감시규정",
    "시장감시규정 시행세칙",
]

SORT_CATEGORY_MAP: Dict[str, str] = {
    ">3": "정관",
    ">4": "위원회·경영",
    ">7>0": "공통업무·지침",
    ">7>2": "유가증권시장",
    ">7>3": "코스닥시장",
    ">7>4": "코넥스시장",
    ">7>5": "파생상품시장",
    ">7>6": "채권·특수시장",
    ">7>7": "일반상품시장",
    ">7>8": "증권청산결제",
    ">7>9": "장외파생청산",
    ">7>10": "거래정보저장소(TR)",
    ">7>11": "시장감시·분쟁조정",
    ">7>12": "회원관리",
}


def normalize_krx_title(title: str) -> str:
    """KRX 규정명을 프로젝트 표준 NFC 문자열로 정규화."""
    if not title:
        return ""
    s = unicodedata.normalize("NFC", str(title))
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"[_ ]*전문(?=(_|\s|$))", "", s)
    s = re.sub(r"[_ ]*(개정문|일부개정)(?=(_|\s|$))", "", s)
    return unicodedata.normalize("NFC", s.strip(" _"))


def parse_krx_date(raw_date: Optional[str]) -> tuple[str, bool]:
    """
    '2026. 09. 14.', '2026.9.14', '6666. 12. 31.', '시행예정' 등에서 YYYYMMDD 추출.

    Returns:
        (yyyymmdd_or_empty, is_sentinel_or_unscheduled)
        - year >= 2100 또는 year < 1950 또는 '시행예정' 등은 센티널/미확정으로 간주해 ("", True) 반환.
    """
    if not raw_date:
        return "", True
    text = str(raw_date).strip()
    if any(tok in text for tok in ("시행예정", "미시행", "예정")):
        m = re.search(r"(\d{4})[.\-/]\s*(\d{1,2})[.\-/]\s*(\d{1,2})", text)
        if not m:
            return "", True
    else:
        m = re.search(r"(\d{4})[.\-/]\s*(\d{1,2})[.\-/]\s*(\d{1,2})", text)
        if not m:
            m8 = re.search(r"(?<!\d)(\d{8})(?!\d)", text)
            if not m8:
                return "", True
            d8 = m8.group(1)
            yr = int(d8[:4])
            if yr >= 2100 or yr < 1950:
                return "", True
            return d8, False

    yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if yr >= 2100 or yr < 1950 or not (1 <= mo <= 12) or not (1 <= dy <= 31):
        return "", True
    return f"{yr:04d}{mo:02d}{dy:02d}", False


def classify_sort_category(sort_key: Optional[str]) -> str:
    """KRX SORT 경로('>7>2', '>7>11' 등)를 사람이 읽기 쉬운 분류명으로 매핑."""
    s = (sort_key or "").strip()
    for prefix, label in sorted(SORT_CATEGORY_MAP.items(), key=lambda kv: -len(kv[0])):
        if s == prefix or s.startswith(prefix + ">"):
            return label
    return "기타"


@dataclass
class CatalogRegulation:
    """rule.krx.co.kr 카탈로그 상의 규정(동일 OBOOKID 기준 통합)."""
    obookid: str
    latest_bookid: str
    regulation_name: str
    raw_title: str
    bookcd: str
    dept_name: str
    sort_key: str
    category_group: str
    latest_revcha: int
    latest_effective_date: str
    raw_startdt: str
    latest_promul_date: str
    promul_no: str
    is_scheduled_only: bool = False
    seed_bookids: List[str] = field(default_factory=list)
    extra_variants: List[Dict] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass
class RevisionEntry:
    """규정의 개별 제·개정 연혁 항목."""
    bookid: str
    obookid: str
    regulation_name: str
    raw_title: str
    revcha: int
    rev_type: str
    effective_date: str         # YYYYMMDD (유효한 시행일, 미확정/센티널이면 "")
    raw_effective_date: str     # 원문 표시 문자열
    promul_date: str = ""       # 공포일 YYYYMMDD (본문 헤더 로드 시 보강)
    promul_no: str = ""         # 예: '규정 제2497호'
    is_scheduled: bool = False  # 시행예정/미확정 또는 오늘 이후 시행일 여부
    is_canonical_for_date: bool = True  # 동일 시행일 복수 차수 중 최종 차수 여부

    def to_dict(self) -> Dict:
        return asdict(self)


class KRXAccessDeniedError(RuntimeError):
    """rule.krx.co.kr이 403 Forbidden(해외 IP 차단·Akamai WAF 등)으로 요청을 거부한 경우."""


def _build_access_denied_message(resp: requests.Response) -> str:
    body = html_lib.unescape(getattr(resp, "text", "") or "")
    is_akamai = ("Access Denied" in body and "edgesuite.net" in body) or ("Reference #" in body)
    ref_match = re.search(r"Reference\s*#\s*([0-9a-fA-F.]+)", body)
    detail = "Akamai Access Denied" if is_akamai else f"HTTP {resp.status_code} Forbidden"
    if ref_match:
        detail += f" (Reference #{ref_match.group(1)})"
    target_url = getattr(resp, "url", None) or INDEX_URL
    return (
        f"rule.krx.co.kr 접근 거부 ({detail}, URL: {target_url}). "
        "KRX 법무포털은 해외 IP(GitHub Actions, Streamlit Cloud 등)의 접속을 차단합니다. "
        "한국 IP 환경의 로컬 PC에서 `./sync.sh` (또는 `python3 scripts/crawl_krx.py --scope all --history latest`)로 수동 동기화하세요."
    )


class KRXRuleClient:
    """rule.krx.co.kr 공식 웹 포털의 규정 목록·연혁·본문 HTML을 안정적으로 조회하는 클라이언트."""

    def __init__(
        self,
        timeout: float = 20.0,
        delay_sec: float = 0.12,
        max_retries: int = 3,
        session: Optional[requests.Session] = None,
    ):
        self.timeout = timeout
        self.delay_sec = delay_sec
        self.max_retries = max_retries
        self.session = session or requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self._csrf: Optional[str] = None
        self._last_request_ts: float = 0.0

    def _throttle(self) -> None:
        if self.delay_sec <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self.delay_sec:
            time.sleep(self.delay_sec - elapsed)
        self._last_request_ts = time.monotonic()

    def init_session(self, force: bool = False) -> str:
        """세션 쿠키와 Spring Security CSRF 토큰을 초기화/갱신."""
        if self._csrf and not force:
            return self._csrf

        self._throttle()
        resp = self.session.get(INDEX_URL, timeout=self.timeout)
        if resp.status_code == 403:
            raise KRXAccessDeniedError(_build_access_denied_message(resp))
        resp.raise_for_status()
        m = re.search(r'name="_csrf"\s+content="([^"]+)"', resp.text)
        if not m:
            m = re.search(r'name="_csrf"\s+value="([^"]+)"', resp.text)
        if not m:
            raise RuntimeError("rule.krx.co.kr 인덱스 페이지에서 CSRF 토큰을 추출할 수 없습니다.")
        self._csrf = m.group(1)
        return self._csrf

    def _post_with_retry(
        self,
        url: str,
        data: Dict,
        referer: str = INDEX_URL,
        expect_json: bool = False,
    ) -> requests.Response:
        """CSRF 자동 복구 및 지수 백오프 재시도를 포함한 POST 호출."""
        last_err: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                csrf = self.init_session(force=(attempt > 1))
                payload = dict(data)
                payload["_csrf"] = csrf
                headers = {
                    "X-CSRF-TOKEN": csrf,
                    "Referer": referer,
                }
                if expect_json:
                    headers["X-Requested-With"] = "XMLHttpRequest"

                self._throttle()
                resp = self.session.post(
                    url,
                    data=payload,
                    headers=headers,
                    timeout=self.timeout,
                )

                # 세션/CSRF 만료 시 서버가 403/404 또는 /out/index.do 리다이렉트 스크립트를 반환
                is_csrf_err = (
                    resp.status_code in (403, 404, 405)
                    or (
                        len(resp.text) < 2500
                        and "/out/index.do" in resp.text
                        and "regulCont" not in resp.text
                    )
                )
                if is_csrf_err:
                    self._csrf = None
                    if attempt < self.max_retries:
                        time.sleep(0.4 * attempt)
                        continue

                resp.raise_for_status()
                if expect_json:
                    # JSON 파싱 가능 여부 사전 검증
                    resp.json()
                return resp
            except KRXAccessDeniedError:
                self._csrf = None
                raise
            except Exception as exc:
                last_err = exc
                self._csrf = None
                if attempt < self.max_retries:
                    time.sleep(0.5 * (2 ** (attempt - 1)))
        raise RuntimeError(f"KRX 포털 요청 실패 ({url}): {last_err}")

    def fetch_catalog(
        self,
        public_only: bool = True,
        page_size: int = 20,
        progress_cb: Optional[Callable[[int, int], None]] = None,
    ) -> List[CatalogRegulation]:
        """
        rule.krx.co.kr의 전체 규정 카탈로그를 페이지네이션으로 조회하고 OBOOKID 기준으로 통합.

        Args:
            public_only: True이면 외부 공개 KRX규정(webgbn=OUT, ~100건), False이면 전체(내부 지침·매뉴얼 포함 ~424건).
            page_size: 페이지당 조회 건수 (서버 기본 20건 고정).
            progress_cb: (fetched, total) 진행률 콜백.
        """
        raw_items: List[Dict] = []
        seen_bookids: set[str] = set()
        total = None
        start = 0

        while True:
            params = {
                "start": start,
                "limit": page_size,
                "pagesize": page_size,
                "page": (start // page_size) + 1,
            }
            if public_only:
                params.update({
                    "webgbn": "OUT",
                    "gbn2": "out",
                    "stit": "규정",
                })

            resp = self._post_with_retry(LIST_DATA_URL, params, referer=MAIN_URL, expect_json=True)
            j = resp.json()
            if total is None:
                total = int(j.get("total") or 0)
            batch = j.get("result") or []
            if not batch:
                break

            new_cnt = 0
            for item in batch:
                bid = str(item.get("BOOKID") or "").strip()
                if bid and bid not in seen_bookids:
                    seen_bookids.add(bid)
                    raw_items.append(item)
                    new_cnt += 1

            if progress_cb and total:
                progress_cb(min(len(raw_items), total), total)

            start += len(batch)
            if new_cnt == 0 or (total and start >= total + page_size):
                break

        return self._group_catalog_by_obookid(raw_items)

    @staticmethod
    def _group_catalog_by_obookid(raw_items: Sequence[Dict]) -> List[CatalogRegulation]:
        """동일 OBOOKID의 현행본·시행예정본 항목을 하나의 CatalogRegulation으로 통합."""
        today_str = datetime.date.today().strftime("%Y%m%d")
        grouped: Dict[str, List[Dict]] = {}
        for item in raw_items:
            obookid = str(item.get("OBOOKID") or item.get("BOOKID") or "").strip()
            if not obookid:
                continue
            grouped.setdefault(obookid, []).append(item)

        catalog: List[CatalogRegulation] = []
        for obookid, variants in grouped.items():
            # 현행본 우선 선택(유효 시행일 <= 오늘 & 최고 revcha), 없으면 최고 revcha 선택
            def _variant_rank(v: Dict) -> tuple:
                eff, is_sent = parse_krx_date(v.get("STARTDT"))
                revcha = int(v.get("REVCHA") or 0)
                is_current = (not is_sent) and bool(eff) and (eff <= today_str)
                is_valid_date = (not is_sent) and bool(eff)
                return (1 if is_current else 0, 1 if is_valid_date else 0, revcha, int(v.get("BOOKID") or 0))

            variants_sorted = sorted(variants, key=_variant_rank, reverse=True)
            primary = variants_sorted[0]
            eff_date, is_sent = parse_krx_date(primary.get("STARTDT"))
            promul_date, _ = parse_krx_date(primary.get("PROMULDT"))
            raw_title = str(primary.get("TITLE") or "").strip()
            canonical = normalize_krx_title(raw_title)
            sort_key = str(primary.get("SORT") or "").strip()

            seed_bookids = []
            for v in variants_sorted:
                bid = str(v.get("BOOKID") or "").strip()
                if bid and bid not in seed_bookids:
                    seed_bookids.append(bid)

            max_revcha = max(int(v.get("REVCHA") or 0) for v in variants)
            catalog.append(
                CatalogRegulation(
                    obookid=obookid,
                    latest_bookid=str(primary.get("BOOKID") or "").strip(),
                    regulation_name=canonical,
                    raw_title=raw_title,
                    bookcd=str(primary.get("BOOKCD") or "").strip(),
                    dept_name=str(primary.get("DEPTNAME") or "").strip(),
                    sort_key=sort_key,
                    category_group=classify_sort_category(sort_key),
                    latest_revcha=max_revcha,
                    latest_effective_date=eff_date,
                    raw_startdt=str(primary.get("STARTDT") or "").strip(),
                    latest_promul_date=promul_date,
                    promul_no=str(primary.get("PROMULNO") or "").strip(),
                    is_scheduled_only=is_sent or (bool(eff_date) and eff_date > today_str),
                    seed_bookids=seed_bookids,
                    extra_variants=variants_sorted,
                )
            )

        catalog.sort(key=lambda c: (c.sort_key, c.regulation_name))
        return catalog

    def fetch_regulation_html(self, bookid: str, noformyn: str = "N") -> tuple[str, str]:
        """
        특정 bookid의 규정 본문 HTML과 SHA-256 해시를 조회.

        Returns:
            (html_text, sha256_hex)
        """
        resp = self._post_with_retry(
            VIEW_URL,
            {"bookid": str(bookid), "noformyn": noformyn},
            referer=MAIN_URL,
            expect_json=False,
        )
        resp.encoding = resp.apparent_encoding or "utf-8"
        if resp.encoding.lower() not in ("utf-8", "utf8"):
            # rule.krx.co.kr은 UTF-8 응답을 내려주므로 utf-8 우선 디코딩
            try:
                html = resp.content.decode("utf-8")
            except UnicodeDecodeError:
                html = resp.text
        else:
            html = resp.text

        sha256_hex = hashlib.sha256(html.encode("utf-8")).hexdigest()
        return html, sha256_hex

    @staticmethod
    def extract_revision_history(
        html: str,
        canonical_name: Optional[str] = None,
        obookid: str = "",
        extra_catalog_variants: Optional[Sequence[Dict]] = None,
        today_str: Optional[str] = None,
    ) -> List[RevisionEntry]:
        """
        regulationView.do HTML에 내장된 연혁 드롭다운에서 전체 과거 제·개정 목록을 추출.
        - 동일 시행일 복수 차수(예: 176차·177차)의 경우 최고 차수만 is_canonical_for_date=True로 마킹.
        - 카탈로그에만 존재하는 시행예정본(extra_catalog_variants)도 병합.
        """
        today = today_str or datetime.date.today().strftime("%Y%m%d")
        soup = BeautifulSoup(html, "lxml")

        # 규정 대표명 폴백 추출
        if not canonical_name:
            t_node = soup.select_one("#regulCont p.title") or soup.select_one("p.title")
            canonical_name = normalize_krx_title(t_node.get_text(" ", strip=True) if t_node else "")

        by_bookid: Dict[str, RevisionEntry] = {}

        for el in soup.select("[onclick*='goRegulationView']"):
            oc = el.get("onclick") or ""
            m_bid = re.search(r"goRegulationView\(\s*'(\d+)'", oc)
            if not m_bid:
                continue
            bid = m_bid.group(1)
            parts = [p.strip() for p in el.stripped_strings if p.strip()]
            raw_title = parts[0] if len(parts) >= 2 else (canonical_name or "")
            meta_line = parts[-1] if parts else ""

            # 예: "제61차 일부개정 2026. 09. 14. 규정  제2497호"
            # 예: "제58차  (타) 일부개정 2026. 04. 28. 규정  제2433호"
            # 예: "제정 2005. 01. 27. 규정  제6호"
            m_cha = re.search(r"제\s*(\d+)\s*차", meta_line)
            revcha = int(m_cha.group(1)) if m_cha else 0

            m_type = re.search(r"((?:\(타\)\s*)?(?:일부개정|전부개정|제정|폐지|타규정개정))", meta_line)
            rev_type = re.sub(r"\s+", " ", m_type.group(1)).strip() if m_type else ("제정" if revcha == 0 else "개정")

            m_date = re.search(r"(\d{4}\.\s*\d{1,2}\.\s*\d{1,2}\.?|시행예정)", meta_line)
            raw_dt = m_date.group(1).strip() if m_date else ""
            eff_dt, is_sent = parse_krx_date(raw_dt)

            m_pno = re.search(r"((?:규정|세칙|지침|기준|요령|정관)?\s*제\s*\d+\s*호)", meta_line)
            promul_no = re.sub(r"\s+", " ", m_pno.group(1)).strip() if m_pno else ""

            is_sched = is_sent or (bool(eff_dt) and eff_dt > today)

            by_bookid[bid] = RevisionEntry(
                bookid=bid,
                obookid=str(obookid or ""),
                regulation_name=canonical_name or normalize_krx_title(raw_title),
                raw_title=raw_title,
                revcha=revcha,
                rev_type=rev_type,
                effective_date=eff_dt,
                raw_effective_date=raw_dt,
                promul_no=promul_no,
                is_scheduled=is_sched,
                is_canonical_for_date=False,
            )

        # 카탈로그에 별도로 노출된 시행예정본 등(드롭다운에 미포함된 bookid) 보완 병합
        if extra_catalog_variants:
            for v in extra_catalog_variants:
                bid = str(v.get("BOOKID") or "").strip()
                if not bid or bid in by_bookid:
                    continue
                raw_dt = str(v.get("STARTDT") or "").strip()
                eff_dt, is_sent = parse_krx_date(raw_dt)
                promul_dt, _ = parse_krx_date(v.get("PROMULDT"))
                revcha = int(v.get("REVCHA") or 0)
                is_sched = is_sent or (bool(eff_dt) and eff_dt > today)
                bookcd = str(v.get("BOOKCD") or "").strip()
                pno_num = str(v.get("PROMULNO") or "").strip()
                pno = f"{bookcd} 제{pno_num}호".strip() if pno_num else ""

                by_bookid[bid] = RevisionEntry(
                    bookid=bid,
                    obookid=str(obookid or v.get("OBOOKID") or ""),
                    regulation_name=canonical_name or normalize_krx_title(v.get("TITLE") or ""),
                    raw_title=str(v.get("TITLE") or "").strip(),
                    revcha=revcha,
                    rev_type=str(v.get("REVCD") or ("제정" if revcha == 0 else "개정")).strip(),
                    effective_date=eff_dt,
                    raw_effective_date=raw_dt,
                    promul_date=promul_dt,
                    promul_no=pno,
                    is_scheduled=is_sched,
                    is_canonical_for_date=False,
                )

        # 동일 시행일(effective_date) 중 최고 차수(동률 시 최고 bookid)를 대표본(is_canonical_for_date=True)으로 지정
        best_for_date: Dict[str, RevisionEntry] = {}
        for entry in by_bookid.values():
            if not entry.effective_date:
                continue
            prev = best_for_date.get(entry.effective_date)
            if prev is None or (entry.revcha, int(entry.bookid)) > (prev.revcha, int(prev.bookid)):
                best_for_date[entry.effective_date] = entry

        for winner in best_for_date.values():
            winner.is_canonical_for_date = True

        # 최신순 정렬 (시행일 DESC, 차수 DESC, bookid DESC)
        revisions = sorted(
            by_bookid.values(),
            key=lambda r: (
                r.effective_date or "00000000",
                r.revcha,
                int(r.bookid) if r.bookid.isdigit() else 0,
            ),
            reverse=True,
        )
        return revisions

    def fetch_regulation_revisions(
        self,
        catalog_entry: CatalogRegulation,
    ) -> tuple[List[RevisionEntry], Dict[str, tuple[str, str]]]:
        """
        규정의 전체 연혁 목록을 조회하면서, 이미 받아온 시드 bookid의 HTML도 캐시로 함께 반환.

        Returns:
            (revisions, prefetched_html_map)  # prefetched_html_map[bookid] = (html, sha256)
        """
        prefetched: Dict[str, tuple[str, str]] = {}
        seed_bid = catalog_entry.latest_bookid or (catalog_entry.seed_bookids[0] if catalog_entry.seed_bookids else "")
        if not seed_bid:
            return [], prefetched

        html, sha = self.fetch_regulation_html(seed_bid)
        prefetched[seed_bid] = (html, sha)
        revisions = self.extract_revision_history(
            html,
            canonical_name=catalog_entry.regulation_name,
            obookid=catalog_entry.obookid,
            extra_catalog_variants=catalog_entry.extra_variants,
        )
        # 혹시 드롭다운이 비어 있는 단건 규정이면 시드 자체를 1개 연혁으로 보장
        if not revisions:
            today_str = datetime.date.today().strftime("%Y%m%d")
            eff_dt = catalog_entry.latest_effective_date
            revisions = [
                RevisionEntry(
                    bookid=seed_bid,
                    obookid=catalog_entry.obookid,
                    regulation_name=catalog_entry.regulation_name,
                    raw_title=catalog_entry.raw_title,
                    revcha=catalog_entry.latest_revcha,
                    rev_type="제정" if catalog_entry.latest_revcha == 0 else "개정",
                    effective_date=eff_dt,
                    raw_effective_date=catalog_entry.raw_startdt,
                    promul_date=catalog_entry.latest_promul_date,
                    promul_no=catalog_entry.promul_no,
                    is_scheduled=(not eff_dt) or (eff_dt > today_str),
                    is_canonical_for_date=bool(eff_dt),
                )
            ]
        return revisions, prefetched

    @staticmethod
    def filter_catalog(
        catalog: Sequence[CatalogRegulation],
        scope: str = "core",
        reg_names: Optional[Sequence[str]] = None,
    ) -> List[CatalogRegulation]:
        """
        카탈로그 필터링:
        - reg_names 지정 시: 지정된 규정명(공백 무시 매칭)만 반환
        - scope='core': 기존 프로젝트 핵심 24개 시장 규정·시행세칙
        - scope='market': KRX 공개 업무규정(>7>*) + 정관(>3) 전체 (~90건)
        - scope='all': 공개 KRX규정 전체 (~100건)
        """
        if reg_names:
            wanted_list = [re.sub(r"\s+", "", normalize_krx_title(r)) for r in reg_names if r and r.strip()]
            matched: List[CatalogRegulation] = []
            seen_ob: set[str] = set()
            for w in wanted_list:
                # 1) 정확 일치 우선 (예: '유가증권시장 업무규정' 지정 시 시행세칙 오매칭 방지)
                exact = [c for c in catalog if re.sub(r"\s+", "", c.regulation_name) == w]
                hits = exact if exact else [c for c in catalog if w in re.sub(r"\s+", "", c.regulation_name)]
                for c in hits:
                    if c.obookid not in seen_ob:
                        seen_ob.add(c.obookid)
                        matched.append(c)
            return matched

        scope_l = (scope or "core").strip().lower()
        if scope_l == "core":
            core_set = {re.sub(r"\s+", "", normalize_krx_title(r)) for r in CORE_MARKET_REGULATIONS}
            return [c for c in catalog if re.sub(r"\s+", "", c.regulation_name) in core_set]
        if scope_l == "market":
            return [c for c in catalog if c.sort_key.startswith(">7") or c.sort_key.startswith(">3")]
        return list(catalog)
