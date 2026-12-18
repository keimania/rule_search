#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
한국거래소(KRX) 규정 체계 정적 형식검증(Static Formal Verification) 엔진.

검증 불변식 (5대 정적 형식검증):
1. 참조 무결성 (Dangling & Deleted Reference Verification):
   - 텍스트 인용 AST + rule.krx.co.kr 공식 링크(krx_official_links) 교차 검증
   - 삭제된 조문·항·호 인용(ERROR), 미존재 조문 인용(ERROR), 미존재 세부 항·호 인용(WARNING)
   - 포털 공식 링크의 삭제/미존재 앵커 오연결 및 구버전 bookid 탐지
2. 순환 참조 탐지 (Tarjan SCC Circular Dependency Verification):
   - 규정 간 순환 고리(CROSS_REG_CYCLE), 정의 조항 순환(DEFINITION_CYCLE),
     3-hop+ 순환 고리(MULTI_HOP_CYCLE), 2-hop 상호참조(MUTUAL_REF) 분리 탐지
3. 상위 규정 ↔ 시행세칙 위임·수임 정합성 (Delegation Completeness Verification):
   - 본 규정의 '세칙으로 정하는...' 위임 조항 대비 파트너 시행세칙 수임 커버리지 산출
   - 미수임 위임 조항 및 삭제/미존재 상위 조문을 근거로 삼는 고아 수임 조항 검출
4. 구조적 정합성 (Structural Well-Formedness Verification):
   - 본칙 중복 참조번호, 불연속 원문자 항 번호(삭제 항 제외), 빈 조문, 본칙→부칙 경계 검증
5. 개정 영향도 시뮬레이션 (Pre-Amendment Transitive Reachability Proof):
   - 특정 조항 삭제·변경 시 1차 직접 영향 및 N-hop 연쇄 파급 경로(BFS) 증명
+ Lean 4 형식명세(.lean) 자동 생성 (커널 검증용 decide 정리 및 반례 출력)
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict, deque
from dataclasses import dataclass, field, asdict
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import pandas as pd

from 규정_txt_to_csv import _CIRCLED_CHARS, repair_hwp_garbled_text

# ----------------------------------------------------------------------
# 1. 조항·원문자·정규화 유틸 (app.py와 독립 실행 가능하도록 자족 정의)
# ----------------------------------------------------------------------
CIRCLED_TO_ARABIC: Dict[str, str] = {}
for _i in range(1, 21):
    CIRCLED_TO_ARABIC[chr(0x245F + _i)] = str(_i)
for _i in range(21, 36):
    CIRCLED_TO_ARABIC[chr(0x3251 + (_i - 21))] = str(_i)
for _i in range(36, 51):
    CIRCLED_TO_ARABIC[chr(0x32B1 + (_i - 36))] = str(_i)

_ARABIC_HANG_RE = re.compile(rf"제?([{_CIRCLED_CHARS}])항")
_BASE_ART_RE = re.compile(r"^(제\d+조(?:의\d+)?)")
_MOK_CHARS = "가나다라마바사아자차카타파하"

_CLAUSE_PARTS_RE = re.compile(
    rf"(제\s*\d+\s*조(?:\s*의\s*\d+)?)"
    rf"(?:\s*제?\s*([{_CIRCLED_CHARS}\d]+)\s*항)?"
    rf"(?:\s*제?\s*(\d+(?:\s*의\s*\d+)?)\s*호)?"
    rf"(?:\s*([{_MOK_CHARS}])\s*목)?"
)
_OUTGOING_CLAUSE_RE = re.compile(
    rf"제\s*\d+\s*조(?:\s*의\s*\d+)?"
    rf"(?:\s*제?\s*[{_CIRCLED_CHARS}\d]+\s*항)?"
    rf"(?:\s*제?\s*\d+\s*호(?:\s*의\s*\d+)?)?"
    rf"(?:\s*[{_MOK_CHARS}]\s*목)?"
)
_SAME_ART_PRONOUN_RE = re.compile(
    rf"(?:같은\s*조|동조)\s*(제?\s*[{_CIRCLED_CHARS}\d]+\s*항"
    rf"(?:\s*제?\s*\d+\s*호(?:\s*의\s*\d+)?)?(?:\s*[{_MOK_CHARS}]\s*목)?|"
    rf"제?\s*\d+\s*호(?:\s*의\s*\d+)?(?:\s*[{_MOK_CHARS}]\s*목)?)"
)
_DELEGATION_RE = re.compile(
    r"(?:세칙|시행세칙)\s*(?:으로|이|에서|에\s*따라|에\s*의하여)\s*(?:정하는|정한다|정할|정한|따로\s*정)"
    r"|세칙으로\s*정하는\s*바"
)
_HISTORICAL_QUALIFIER_RE = re.compile(
    r"(?:종전의?|개정\s*전의?|폐지\s*전의?|구\s*)\s*(?:「[^」]{2,60}」\s*)?(?:규정|세칙|시행세칙|법|영)?\s*$"
)

# 외부 법령/타기관 규정 접두어 (DB 내 KRX 규정이 아닌 정상 외부 참조)
_EXTERNAL_STATUTE_KEYWORDS = (
    "법시행령", "법시행규칙", "시행령", "시행규칙", "대통령령", "총리령", "부령",
    "자본시장법", "상법", "민법", "형법", "외부감사법", "공정거래법", "벤처기업법",
    "전자증권법", "자산유동화법", "채무자회생법", "법인세법", "소득세법", "국세기본법",
    "조세특례제한법", "외국환거래법", "은행법", "보험업법", "신용정보법", "금융사지배구조법",
    "발행·공시규정", "발행공시규정", "금융투자업규정", "증권의발행및공시등에관한규정",
    "금융위원회", "금융감독원", "예탁결제원", "다자간매매체결회사", "업무기준",
    "국고채권운영규정", "국고채권", "법률", "규칙",
)

_GOVERNING_PREFIX_RE = re.compile(
    r"「[^」]{2,80}」(?:\s*\(이하\s*[\"“][^\"”]{1,30}[\"”]\s*(?:이?라\s*한다|라\s*함)\))?"
    r"|『[^』]{2,80}』(?:\s*\(이하\s*[\"“][^\"”]{1,30}[\"”]\s*(?:이?라\s*한다|라\s*함)\))?"
    r"|(?:유가증권시장|코스닥시장|코넥스시장|파생상품시장|증권시장|장외파생상품|KRX\s*금시장|배출권\s*거래시장)\s*"
    r"(?:청산결제\s*)?(?:업무|상장|공시|운영|청산|시장감시)\s*규정(?:\s*시행세칙)?"
    r"|(?:시장감시|회원관리|분쟁조정|거래정보저장업무|국고채권\s*운영)\s*규정(?:\s*시행세칙)?"
    r"|(?:발행·공시규정|금융투자업규정|업무기준|법\s*시행령|법\s*시행규칙|시행령|시행규칙)"
    r"|(?:같은|동|이|본|당해|해당|종전)\s*(?:법\s*시행령|법\s*시행규칙|시행령|시행규칙|규정|세칙|시행세칙|규칙|법|법률|영|지침|기준)"
    r"|(?<![가-힣])[가-힣·]{1,24}(?:\s*에\s*관한\s*)?(?:특별법|기본법|법률|법|시행령|시행규칙)(?:\s*\(이하\s*[\"“][^\"”]{1,30}[\"”]\s*(?:이?라\s*한다|라\s*함)\))?(?=\s|$)"
    r"|(?<![가-힣])(?:상장규정|업무규정|공시규정|시행세칙|세칙)(?=\s|$)"
    r"|(?<!조의\s)(?<!항의\s)(?<!호의\s)(?<![가-힣])(?:규정|법률|법|영)(?=\s|$)"
)

_NON_LAW_TRAILING = {
    "방법", "운영", "절차", "기준", "범위", "사유", "요건", "효과", "대상",
    "기간", "시간", "가격", "수량", "금액", "비율", "한도", "단위", "방식",
}

_CHAIN_ALLOW_RE = re.compile(
    rf"^[\s,·ㆍ/및또는와과부터내지~\-]*"
    rf"(?:(?:제\s*\d+\s*조(?:\s*의\s*\d+)?"
    rf"|제?\s*[{_CIRCLED_CHARS}\d]+\s*항"
    rf"|제?\s*\d+\s*호(?:\s*의\s*\d+)?"
    rf"|[{_MOK_CHARS}]\s*목"
    rf"|\(\d+\)|\(\s*이하[^)]*\)"
    rf"|각\s*호(?:의\s*어느\s*하나)?|각\s*목(?:의\s*어느\s*하나)?|본문|단서|전단|후단|외의\s*부분"
    rf"|에\s*따른\s*(?:간이|소규모)?[가-힣·\s]{{1,18}}(?=\s*(?:및|또는|와|과|,|·))"
    rf"|까지)[\s,·ㆍ/및또는와과부터내지~\-]*)*$"
)


_WHITESPACE_RE = re.compile(r"\s+")


@lru_cache(maxsize=65536)
def to_arabic_ref(ref_no: str) -> str:
    """'제20조의2제①항제1호가목' -> '제20조의2제1항제1호가목' (공백 제거·항 아라비아 통일)."""
    if not ref_no:
        return ""
    s = _WHITESPACE_RE.sub("", repair_hwp_garbled_text(str(ref_no)))
    return _ARABIC_HANG_RE.sub(lambda m: f"제{CIRCLED_TO_ARABIC.get(m.group(1), m.group(1))}항", s)


def extract_base_article(ref_no: str) -> str:
    s = to_arabic_ref(ref_no)
    m = _BASE_ART_RE.match(s)
    return m.group(1) if m else s


def extract_market_prefix(reg_name: str) -> str:
    for mk in (
        "유가증권시장", "코스닥시장", "코넥스시장", "파생상품시장", "증권시장",
        "KRX금시장", "KRX석유시장", "배출권 거래시장", "장외파생상품", "신종증권시장",
    ):
        if (reg_name or "").startswith(mk):
            return mk
    return ""


def get_partner_reg(reg_name: str, reg_nospace_map: Optional[Dict[str, str]] = None) -> str:
    """상위 규정 ↔ 시행세칙 파트너명 반환 (공백 유무 차이 '분쟁조정규정시행세칙' 등 자동 대응)."""
    if not reg_name:
        return ""
    if "시행세칙" in reg_name:
        base = reg_name.replace(" 시행세칙", "").replace("시행세칙", "").strip()
        if reg_nospace_map:
            return reg_nospace_map.get(re.sub(r"\s+", "", base), base)
        return base
    cand = f"{reg_name} 시행세칙"
    if reg_nospace_map:
        return reg_nospace_map.get(re.sub(r"\s+", "", cand), cand)
    return cand


_DOC_ALIAS_RE = re.compile(
    r"(?:「([^」]{2,80})」|『([^』]{2,80})』)"
    r"\s*\(\s*이하\s*(?:이\s*(?:장|절|관|조|항|호|목|규정|세칙|지침|기준|요령)에서\s*)?"
    r"[\"“']([^\"”']{1,35})[\"”']\s*(?:이?라\s*한다|라\s*함)"
)


def extract_document_aliases(nodes: Sequence[ClauseNode]) -> Dict[str, str]:
    """
    단일 규정 본문 전체에서 '「정식 규정명」(이하 "약칭"이라 한다)' 선언을 수집하여
    문서 전용 약칭 심볼 테이블({공백제거약칭: 정식명칭}) 구축.
    """
    aliases: Dict[str, str] = {}
    for n in nodes:
        if n.is_addendum or n.is_deleted or "이하" not in (n.content or ""):
            continue
        for m in _DOC_ALIAS_RE.finditer(n.content):
            full_name = (m.group(1) or m.group(2) or "").strip()
            short_alias = re.sub(r"\s+", "", (m.group(3) or "").strip())
            if full_name and short_alias and short_alias not in aliases:
                aliases[short_alias] = full_name
    return aliases


def is_deleted_article_row(ref_no: str, title: str, content: str) -> bool:
    """조 단위 전체 삭제 여부 엄격 판별 (항/호 부분 삭제와 명확히 분리)."""
    norm = to_arabic_ref(ref_no)
    base = extract_base_article(norm)
    if norm != base:
        return False
    t = (title or "").strip()
    c = (content or "").strip()
    if t == "삭제":
        return True
    return bool(re.match(r"^제\s*\d+\s*조(?:\s*의\s*\d+)?\s*삭제(?:\s|<|$)", c))


def is_deleted_subclause_row(ref_no: str, title: str, content: str) -> bool:
    """항·호·목 단위 부분 삭제 여부 엄격 판별."""
    norm = to_arabic_ref(ref_no)
    base = extract_base_article(norm)
    if norm == base:
        return is_deleted_article_row(ref_no, title, content)
    c = (content or "").strip()
    return bool(re.match(rf"^(?:[{_CIRCLED_CHARS}]|\d+(?:의\d+)?\.|[가-하]\.)?\s*삭제(?:\s|<|$)", c))


def parse_clause_hierarchy(norm_ref: str) -> Tuple[str, str, str, str]:
    """정규화된 참조번호에서 (조, 항숫자, 호숫자, 목문자) 반환."""
    m = _CLAUSE_PARTS_RE.match(to_arabic_ref(norm_ref))
    if not m:
        return extract_base_article(norm_ref), "", "", ""
    jo = re.sub(r"\s+", "", m.group(1) or "")
    hang_raw = m.group(2) or ""
    hang = CIRCLED_TO_ARABIC.get(hang_raw, hang_raw)
    ho = re.sub(r"\s+", "", m.group(3) or "")
    mok = m.group(4) or ""
    return jo, hang, ho, mok


# ----------------------------------------------------------------------
# 2. 데이터 모델
# ----------------------------------------------------------------------
@dataclass
class ClauseNode:
    regulation_name: str
    reg_date: str
    ref_no: str
    norm_ref: str
    base_article: str
    article_title: str
    content: str
    is_addendum: bool
    is_deleted: bool
    row_id: int = 0


@dataclass
class CitationEdge:
    source_reg: str
    source_date: str
    source_ref: str
    source_base_art: str
    target_reg: str
    target_ref: str
    target_base_art: str
    raw_label: str
    category: str       # "internal" | "partner" | "external_krx" | "external_statute" | "historical"
    evidence: str       # "text" | "official_link"
    snippet: str = ""
    official_bookid: str = ""


@dataclass
class VerificationIssue:
    severity: str       # "ERROR" | "WARNING" | "INFO"
    category: str       # "DELETED_ARTICLE_REF" | "MISSING_ARTICLE_REF" | ...
    source_reg: str
    source_date: str
    source_ref: str
    target_reg: str
    target_ref: str
    evidence: str       # "text" | "official_link" | "structure"
    message: str
    snippet: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CycleFinding:
    severity: str       # "WARNING" | "INFO"
    cycle_type: str     # "CROSS_REG_CYCLE" | "DEFINITION_CYCLE" | "MULTI_HOP_CYCLE" | "MUTUAL_REF"
    length: int
    regulations: List[str]
    path: List[str]     # ["규정A 제1조", "규정B 제2조", ..., "규정A 제1조"]
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DelegationFinding:
    parent_reg: str
    partner_reg: str
    parent_ref: str
    parent_base_art: str
    parent_title: str
    status: str         # "IMPLEMENTED" | "UNIMPLEMENTED"
    implementing_refs: List[str] = field(default_factory=list)
    snippet: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RegulatoryGraph:
    reg_dates: Dict[str, str]
    nodes_by_reg: Dict[str, List[ClauseNode]]
    active_articles: Dict[str, Set[str]]
    deleted_articles: Dict[str, Set[str]]
    active_clauses: Dict[str, Set[str]]
    deleted_clauses: Dict[str, Set[str]]
    article_titles: Dict[Tuple[str, str], str]
    article_has_hang: Dict[str, Set[str]]
    text_edges: List[CitationEdge]
    official_links_raw: List[Dict[str, Any]]
    book_meta: Dict[str, Tuple[str, str, str]]          # bookid -> (obookid, reg_name, eff_date)
    latest_book_by_reg: Dict[str, Tuple[str, str]]      # reg_name -> (latest_bookid, eff_date)
    addendum_violations: List[VerificationIssue] = field(default_factory=list)


# ----------------------------------------------------------------------
# 3. 고정밀 텍스트 인용 추출기 (외부 법령·연속 열거·대명사 복원·오탐 차단)
# ----------------------------------------------------------------------
def _is_external_statute_prefix(prefix_clean: str) -> bool:
    if not prefix_clean:
        return False
    if prefix_clean in ("법", "영", "시행령", "시행규칙", "법시행령", "법시행규칙", "법률", "같은법", "동법", "같은영", "동영", "이법"):
        return True
    for kw in _EXTERNAL_STATUTE_KEYWORDS:
        if kw in prefix_clean:
            return True
    # 'OO법', 'OO령', 'OO법률' 형태
    if re.search(r"(?:법|법률|시행령|시행규칙)$", prefix_clean) and "규정" not in prefix_clean and "세칙" not in prefix_clean:
        return True
    return False


def _detect_governing_prefix_precise(
    content: str,
    start: int,
    extra_alias_re: Optional[re.Pattern] = None,
) -> Tuple[Optional[str], bool]:
    """
    content[start:] 조항 인용을 지배하는 접두어와 과거/종전 수식어 여부 반환.
    Returns: (governing_prefix_or_None, is_historical)
    """
    chunk = content[max(0, start - 260):start]
    # 문장 경계 분할 (단, 소수점/날짜 마침표·호 번호는 제외하고 문장 종결 마침표만 분할)
    before = re.split(r"(?:(?<!\d)\.\s+|\n|;)", chunk)[-1]
    is_hist = bool(_HISTORICAL_QUALIFIER_RE.search(before))

    base_matches = list(_GOVERNING_PREFIX_RE.finditer(before))
    matches = list(base_matches)
    if extra_alias_re is not None:
        for em in extra_alias_re.finditer(before):
            # 이미 더 긴 접두어 매치(예: 「유가증권시장 상장규정」, '같은 규정') 내부에 포함된 부분 매치는 제외
            if any(bm.start() <= em.start() and em.end() <= bm.end() for bm in base_matches):
                continue
            matches.append(em)
        # 시작 위치 오름차순, 동일 끝 위치에서는 더 긴 매치(더 앞선 start)가 reversed()에서 먼저 선택되도록 정렬
        matches.sort(key=lambda mm: (mm.end(), -mm.start()))

    for m in reversed(matches):
        p_raw = m.group(0).strip()
        p_head = re.sub(r"\s*\(이하[^)]*\)$", "", p_raw).strip()
        last_tok = p_head.split()[-1] if p_head else ""
        if last_tok in _NON_LAW_TRAILING:
            continue

        after_p = before[m.end():]
        if after_p.strip() == "" or _CHAIN_ALLOW_RE.match(after_p):
            # '같은 규정' / '동 규정' / '같은 법' 등은 같은 문장 내 직전 명시 법령/규정으로 복원
            if re.match(r"^(?:같은|동)\s*(?:규정|세칙|시행세칙|규칙|법|법률|영|시행령|지침|기준|요령)$", p_head):
                earlier = before[:m.start()]
                quoted = re.findall(r"「[^」]{2,80}」|『[^』]{2,80}』", earlier)
                if quoted:
                    return quoted[-1], is_hist
                # 꺾쇠 없는 명시 규정명 (예: '상장규정 제53조 또는 같은 규정 제72조')
                named = re.findall(
                    r"(?:(?:유가증권시장|코스닥시장|코넥스시장|파생상품시장|증권시장|장외파생상품|KRX\s*금시장|KRX\s*석유시장|배출권\s*거래시장)\s*)?"
                    r"(?:청산결제\s*)?(?:청산업무규정|상장규정|업무규정|공시규정|운영규정|시장감시규정|회원관리규정|분쟁조정규정)(?:\s*시행세칙)?",
                    earlier,
                )
                if named:
                    return named[-1], is_hist
            return p_head, is_hist
    return None, is_hist


def _resolve_prefix_to_reg(
    prefix: Optional[str],
    curr_reg: str,
    reg_nospace_map: Dict[str, str],
    doc_aliases: Optional[Dict[str, str]] = None,
) -> Tuple[str, str]:
    """
    지배 접두어를 (resolved_reg_name, category)로 해석.
    category: "internal" | "partner" | "external_krx" | "external_statute"
    """
    if not prefix:
        return curr_reg, "internal"

    p_clean = re.sub(r"[「」『』\"'“”\s]+", "", prefix)
    is_curr_rule = "시행세칙" in curr_reg
    partner = get_partner_reg(curr_reg, reg_nospace_map)
    curr_ns = re.sub(r"\s+", "", curr_reg)

    # 0) 문서 내 명시적 선언 약칭 심볼 테이블 최우선 해석 ('「OO규정」(이하 "청산업무규정"이라 한다)')
    if doc_aliases and p_clean in doc_aliases:
        aliased_full = doc_aliases[p_clean]
        aliased_ns = re.sub(r"[「」『』\"'“”\s]+", "", aliased_full)
        if _is_external_statute_prefix(aliased_ns):
            return aliased_ns, "external_statute"
        if aliased_ns in reg_nospace_map:
            resolved = reg_nospace_map[aliased_ns]
            cat = "internal" if resolved == curr_reg else ("partner" if resolved == partner else "external_krx")
            return resolved, cat
        return aliased_ns, "external_statute"

    if _is_external_statute_prefix(p_clean):
        return p_clean, "external_statute"

    # 1) 자체 내부 지칭 (규정/세칙/지침/기준/요령/정관/계약서)
    if p_clean in {
        curr_ns,
        "이지침", "본지침", "동지침", "같은지침",
        "이기준", "본기준", "동기준", "같은기준",
        "이요령", "본요령", "동요령",
        "이정관", "본정관", "이계약서", "본계약서",
    }:
        return curr_reg, "internal"

    if is_curr_rule:
        if p_clean in {"세칙", "시행세칙", "이세칙", "이시행세칙", "동세칙", "본세칙", "당해세칙", "해당세칙", "같은세칙"}:
            return curr_reg, "internal"
        if p_clean in {"규정", "이규정", "당해규정", "해당규정", "동규정", "본규정", "같은규정"}:
            if partner in reg_nospace_map.values():
                return partner, "partner"
            return partner, "external_statute"
    else:
        if p_clean in {"규정", "이규정", "동규정", "본규정", "당해규정", "해당규정", "같은규정"}:
            return curr_reg, "internal"
        if p_clean in {"세칙", "시행세칙", "당해세칙", "해당세칙"}:
            if partner in reg_nospace_map.values():
                return partner, "partner"
            return partner, "external_statute"

    # 2) DB 등록 KRX 규정 정식 명칭 매칭
    if p_clean in reg_nospace_map:
        resolved = reg_nospace_map[p_clean]
        if resolved == curr_reg:
            return resolved, "internal"
        if resolved == partner:
            return resolved, "partner"
        return resolved, "external_krx"

    # 부분 포함 매칭 (규정 vs 시행세칙 엄격 분리)
    for k_ns, full_r in sorted(reg_nospace_map.items(), key=lambda kv: -len(kv[0])):
        if len(k_ns) >= 4 and k_ns in p_clean:
            if ("세칙" in k_ns) != ("세칙" in p_clean):
                continue
            if full_r == curr_reg:
                return full_r, "internal"
            if full_r == partner:
                return full_r, "partner"
            return full_r, "external_krx"

    # 3) 동일 시장 내 약칭 (예: 코스닥시장 업무규정 시행세칙 내 '상장규정 제53조' -> 코스닥시장 상장규정)
    curr_mk = extract_market_prefix(curr_reg)
    if curr_mk and p_clean in {
        "상장규정", "업무규정", "공시규정", "운영규정",
        "상장규정시행세칙", "업무규정시행세칙", "공시규정시행세칙", "운영규정시행세칙",
    }:
        cand_ns = re.sub(r"\s+", "", f"{curr_mk}{p_clean}")
        if cand_ns in reg_nospace_map:
            resolved = reg_nospace_map[cand_ns]
            cat = "internal" if resolved == curr_reg else ("partner" if resolved == partner else "external_krx")
            return resolved, cat

    # DB 미등록 외부 KRX 지침/내규/외부 법령
    return p_clean, "external_statute"


def extract_citations_from_clause(
    node: ClauseNode,
    reg_nospace_map: Dict[str, str],
    external_law_texts_in_clause: Optional[Set[str]] = None,
    doc_aliases: Optional[Dict[str, str]] = None,
    extra_alias_re: Optional[re.Pattern] = None,
) -> List[CitationEdge]:
    """단일 본칙 조항에서 모든 정밀 인용 엣지 추출 (외부 법령·문서 약칭·종전 참조 자동 처리)."""
    content = repair_hwp_garbled_text(node.content or "")
    if not content:
        return []

    ext_texts = external_law_texts_in_clause or set()
    edges: List[CitationEdge] = []
    seen: Set[Tuple[str, str]] = set()

    # 1) 명시적 '제X조(의Y)(제A항)(제B호)(C목)' 인용 추출
    for m in _OUTGOING_CLAUSE_RE.finditer(content):
        raw_clause = m.group(0)
        norm_clause = to_arabic_ref(raw_clause)
        base_art = extract_base_article(norm_clause)

        prefix, is_hist = _detect_governing_prefix_precise(content, m.start(), extra_alias_re=extra_alias_re)

        # 포털 공식 external_law 링크가 정확히 이 조문 문자열을 외부 법령으로 태그했으면 외부 법령 처리
        if not prefix and (raw_clause.strip() in ext_texts or base_art in ext_texts):
            continue

        if is_hist:
            continue

        target_reg, cat = _resolve_prefix_to_reg(prefix, node.regulation_name, reg_nospace_map, doc_aliases=doc_aliases)
        if cat == "external_statute":
            continue

        key = (target_reg, norm_clause)
        if key in seen:
            continue
        seen.add(key)

        full_lbl = f"{prefix} {raw_clause}".strip() if prefix else raw_clause.strip()
        edges.append(
            CitationEdge(
                source_reg=node.regulation_name,
                source_date=node.reg_date,
                source_ref=node.ref_no,
                source_base_art=node.base_article,
                target_reg=target_reg,
                target_ref=norm_clause,
                target_base_art=base_art,
                raw_label=full_lbl,
                category=cat,
                evidence="text",
                snippet=content[:180],
            )
        )

    # 2) '같은 조 제N항' / '동조 제N항' 대명사 복원
    if "같은" in content or "동조" in content:
        for sm in _SAME_ART_PRONOUN_RE.finditer(content):
            sent_start = max(
                content.rfind(". ", 0, sm.start()),
                content.rfind("\n", 0, sm.start()),
                content.rfind(";", 0, sm.start()),
            ) + 1
            prior = content[sent_start:sm.start()]
            prior_arts = list(re.finditer(r"제\s*\d+\s*조(?:\s*의\s*\d+)?", prior))
            if not prior_arts:
                continue
            last_art_m = prior_arts[-1]
            abs_pos = sent_start + last_art_m.start()
            prefix, is_hist = _detect_governing_prefix_precise(content, abs_pos, extra_alias_re=extra_alias_re)
            if is_hist:
                continue
            target_reg, cat = _resolve_prefix_to_reg(prefix, node.regulation_name, reg_nospace_map, doc_aliases=doc_aliases)
            if cat == "external_statute":
                continue

            base_art = extract_base_article(last_art_m.group(0))
            sub_str = to_arabic_ref(sm.group(1))
            norm_clause = f"{base_art}{sub_str}"
            key = (target_reg, norm_clause)
            if key in seen:
                continue
            seen.add(key)

            edges.append(
                CitationEdge(
                    source_reg=node.regulation_name,
                    source_date=node.reg_date,
                    source_ref=node.ref_no,
                    source_base_art=node.base_article,
                    target_reg=target_reg,
                    target_ref=norm_clause,
                    target_base_art=base_art,
                    raw_label=f"{(prefix + ' ') if prefix else ''}{sm.group(0)} (→ {norm_clause})",
                    category=cat,
                    evidence="text",
                    snippet=content[:180],
                )
            )

    return edges


# ----------------------------------------------------------------------
# 4. 그래프 빌더 (SQLite / PostgreSQL 양쪽 완전 호환)
# ----------------------------------------------------------------------
def _load_snapshot_rows(
    conn: Any,
    reg_names: Optional[Sequence[str]] = None,
    date_overrides: Optional[Dict[str, str]] = None,
) -> List[Tuple]:
    cur = conn.cursor()
    cur.execute("SELECT regulation_name, MAX(reg_date) FROM regulation_history GROUP BY regulation_name")
    latest_map = {str(r[0]): str(r[1]) for r in cur.fetchall() if r[0] and r[1]}
    if date_overrides:
        latest_map.update(date_overrides)
    if reg_names:
        wanted = set(reg_names)
        latest_map = {k: v for k, v in latest_map.items() if k in wanted}
    if not latest_map:
        return []

    # SQLite / PostgreSQL 공통: 최신본 행 일괄 로드
    is_pg = "sqlite3" not in (type(conn).__module__ or "")
    ph = "%s" if is_pg else "?"
    conds = " OR ".join([f"(regulation_name = {ph} AND reg_date = {ph})" for _ in latest_map])
    params: List[str] = []
    for rn, rd in sorted(latest_map.items()):
        params.extend([rn, rd])
    cur.execute(
        f"SELECT id, regulation_name, reg_date, unique_key, ref_no, article_title, content "
        f"FROM regulation_history WHERE {conds} ORDER BY regulation_name, id",
        params,
    )
    return cur.fetchall()


def build_regulatory_graph(
    conn: Any,
    reg_names: Optional[Sequence[str]] = None,
    date_overrides: Optional[Dict[str, str]] = None,
) -> RegulatoryGraph:
    """DB의 최신(또는 지정) 개정본으로부터 전체 규정 그래프와 심볼 테이블을 구축."""
    raw_rows = _load_snapshot_rows(conn, reg_names=reg_names, date_overrides=date_overrides)
    by_reg_raw: Dict[str, List[Tuple]] = defaultdict(list)
    reg_dates: Dict[str, str] = {}
    for row in raw_rows:
        rn, rd = str(row[1]), str(row[2])
        by_reg_raw[rn].append(row)
        reg_dates[rn] = rd

    # 보조 메타데이터(공식 링크, bookid 매핑) 안전 로드 (테이블 미존재 구버전 DB도 호환)
    cur = conn.cursor()
    book_meta: Dict[str, Tuple[str, str, str]] = {}
    latest_book_by_reg: Dict[str, Tuple[str, str]] = {}
    official_links_raw: List[Dict[str, Any]] = []
    ext_law_by_clause: Dict[Tuple[str, str, str], Set[str]] = defaultdict(set)

    try:
        cur.execute("SELECT bookid, obookid, regulation_name, effective_date FROM krx_revision_metadata")
        for r in cur.fetchall():
            if r[0] and r[2]:
                book_meta[str(r[0])] = (str(r[1] or ""), str(r[2]), str(r[3] or ""))
    except Exception:
        pass

    try:
        cur.execute("SELECT latest_bookid, regulation_name, latest_effective_date FROM krx_regulation_catalog")
        for r in cur.fetchall():
            if r[0] and r[1]:
                latest_book_by_reg[str(r[1])] = (str(r[0]), str(r[2] or ""))
    except Exception:
        pass

    try:
        if reg_dates:
            is_pg = "sqlite3" not in (type(conn).__module__ or "")
            ph = "%s" if is_pg else "?"
            conds = " OR ".join([f"(regulation_name = {ph} AND reg_date = {ph})" for _ in reg_dates])
            params: List[str] = []
            for rn, rd in sorted(reg_dates.items()):
                params.extend([rn, rd])
            cur.execute(
                f"SELECT bookid, regulation_name, reg_date, source_ref_no, is_addendum, "
                f"target_bookid, target_anchor, link_text, link_type "
                f"FROM krx_official_links WHERE {conds}",
                params,
            )
            for r in cur.fetchall():
                item = {
                    "bookid": str(r[0] or ""),
                    "regulation_name": str(r[1] or ""),
                    "reg_date": str(r[2] or ""),
                    "source_ref_no": str(r[3] or ""),
                    "is_addendum": int(r[4] or 0),
                    "target_bookid": str(r[5] or ""),
                    "target_anchor": str(r[6] or ""),
                    "link_text": str(r[7] or ""),
                    "link_type": str(r[8] or ""),
                }
                official_links_raw.append(item)
                if item["link_type"] == "external_law" and item["is_addendum"] == 0:
                    k = (item["regulation_name"], item["reg_date"], to_arabic_ref(item["source_ref_no"]))
                    ext_law_by_clause[k].add(item["link_text"].strip())
                    ext_law_by_clause[k].add(extract_base_article(item["link_text"]))
    except Exception:
        pass

    # 심볼 테이블 구축 및 본칙/부칙 경계 검증
    nodes_by_reg: Dict[str, List[ClauseNode]] = {}
    active_articles: Dict[str, Set[str]] = defaultdict(set)
    deleted_articles: Dict[str, Set[str]] = defaultdict(set)
    active_clauses: Dict[str, Set[str]] = defaultdict(set)
    deleted_clauses: Dict[str, Set[str]] = defaultdict(set)
    article_titles: Dict[Tuple[str, str], str] = {}
    article_has_hang: Dict[str, Set[str]] = defaultdict(set)
    addendum_violations: List[VerificationIssue] = []

    for rn, rlist in sorted(by_reg_raw.items()):
        nodes: List[ClauseNode] = []
        max_art = 0
        bare_1_seen = False
        in_addendum = False
        seen_addendum_uk = False

        for rid, _, rd, uk, ref_no, title, content in rlist:
            uk_str = str(uk or "")
            ref_str = str(ref_no or "")
            title_str = str(title or "")
            content_str = repair_hwp_garbled_text(str(content or ""))

            is_uk_add = uk_str.startswith("부칙_")
            if is_uk_add:
                in_addendum = True
                seen_addendum_uk = True
            else:
                if seen_addendum_uk:
                    addendum_violations.append(
                        VerificationIssue(
                            severity="WARNING",
                            category="ADDENDUM_ORDER_VIOLATION",
                            source_reg=rn,
                            source_date=rd,
                            source_ref=ref_str,
                            target_reg=rn,
                            target_ref=ref_str,
                            evidence="structure",
                            message=f"부칙 이후에 본칙 키({uk_str})가 등장하여 문서 경계 순서가 역전되었습니다.",
                            snippet=content_str[:120],
                        )
                    )
                m = re.match(r"^제(\d+)조", ref_str)
                if m:
                    an = int(m.group(1))
                    if an < max_art or (ref_str == "제1조" and bare_1_seen):
                        in_addendum = True
                    else:
                        max_art = max(max_art, an)
                        if ref_str == "제1조":
                            bare_1_seen = True

            norm_ref = to_arabic_ref(ref_str)
            base_art = extract_base_article(norm_ref)
            is_del = is_deleted_subclause_row(ref_str, title_str, content_str)

            node = ClauseNode(
                regulation_name=rn,
                reg_date=rd,
                ref_no=ref_str,
                norm_ref=norm_ref,
                base_article=base_art,
                article_title=title_str,
                content=content_str,
                is_addendum=in_addendum,
                is_deleted=is_del,
                row_id=int(rid),
            )
            nodes.append(node)

            if not in_addendum:
                if base_art and (rn, base_art) not in article_titles and title_str:
                    article_titles[(rn, base_art)] = title_str
                if "항" in norm_ref:
                    article_has_hang[rn].add(base_art)
                if is_del:
                    deleted_clauses[rn].add(norm_ref)
                    if is_deleted_article_row(ref_str, title_str, content_str):
                        deleted_articles[rn].add(base_art)
                else:
                    active_clauses[rn].add(norm_ref)
                    if base_art:
                        active_articles[rn].add(base_art)

        # 삭제 조문으로 표시되었지만 실제 활성 하위 항이 남아있으면 활성 조문으로 보정
        deleted_articles[rn] -= active_articles[rn]
        nodes_by_reg[rn] = nodes

    # 전체 본칙 텍스트 인용 엣지 구축 (문서별 선언 약칭 심볼 테이블 적용)
    reg_nospace_map = {re.sub(r"\s+", "", r): r for r in nodes_by_reg.keys()}
    text_edges: List[CitationEdge] = []
    for rn, nodes in nodes_by_reg.items():
        doc_aliases = extract_document_aliases(nodes)
        extra_alias_re = None
        # 기본 정규식에 없는 문서 고유 약칭(예: '청산업무규정', '운영규정', '업무규정시행세칙', '회원시스템접속지침') 매칭 패턴 생성
        builtin_short = {"규정", "세칙", "시행세칙", "법", "법률", "영", "시행령", "시행규칙", "규칙"}
        custom_pats = []
        for al in sorted(doc_aliases.keys(), key=len, reverse=True):
            if len(al) >= 2 and al not in builtin_short:
                # 공백 유무 유연 매칭 ('업무규정 시행세칙' <-> '업무규정시행세칙')
                pat = r"\s*".join(re.escape(ch) for ch in al)
                custom_pats.append(pat)
        if custom_pats:
            extra_alias_re = re.compile(r"(?<![가-힣「『])(?:" + "|".join(custom_pats) + r")(?=\s|$)")

        for node in nodes:
            if node.is_addendum or node.is_deleted:
                continue
            ext_set = ext_law_by_clause.get((rn, node.reg_date, node.norm_ref))
            text_edges.extend(
                extract_citations_from_clause(
                    node,
                    reg_nospace_map,
                    ext_set,
                    doc_aliases=doc_aliases,
                    extra_alias_re=extra_alias_re,
                )
            )

    return RegulatoryGraph(
        reg_dates=reg_dates,
        nodes_by_reg=nodes_by_reg,
        active_articles=active_articles,
        deleted_articles=deleted_articles,
        active_clauses=active_clauses,
        deleted_clauses=deleted_clauses,
        article_titles=article_titles,
        article_has_hang=article_has_hang,
        text_edges=text_edges,
        official_links_raw=official_links_raw,
        book_meta=book_meta,
        latest_book_by_reg=latest_book_by_reg,
        addendum_violations=addendum_violations,
    )


# ----------------------------------------------------------------------
# 5. 불변식 1: 참조 무결성 (텍스트 인용 + 포털 공식 링크)
# ----------------------------------------------------------------------
def verify_reference_integrity(graph: RegulatoryGraph) -> Dict[str, Any]:
    """
    텍스트 인용 및 포털 공식 링크의 참조 무결성 검증.
    Invariant: ∀ (u -> v) ∈ E_in_DB, v ∈ V_active.
    """
    issues: List[VerificationIssue] = []
    seen_issues: Set[Tuple] = set()

    def _add(issue: VerificationIssue) -> None:
        k = (issue.category, issue.source_reg, issue.source_ref, issue.target_reg, issue.target_ref, issue.evidence)
        if k not in seen_issues:
            seen_issues.add(k)
            issues.append(issue)

    # (A) 텍스트 인용 검증
    for edge in graph.text_edges:
        t_reg = edge.target_reg
        if t_reg not in graph.nodes_by_reg:
            continue
        t_art = edge.target_base_art
        t_ref = edge.target_ref

        if t_art in graph.deleted_articles[t_reg]:
            _add(
                VerificationIssue(
                    severity="ERROR",
                    category="DELETED_ARTICLE_REF",
                    source_reg=edge.source_reg,
                    source_date=edge.source_date,
                    source_ref=edge.source_ref,
                    target_reg=t_reg,
                    target_ref=t_ref,
                    evidence="text",
                    message=f"삭제된 조문 [{t_reg} {t_art}]을 현행 본칙에서 인용하고 있습니다 ({edge.raw_label}).",
                    snippet=edge.snippet,
                )
            )
            continue

        if t_art not in graph.active_articles[t_reg]:
            _add(
                VerificationIssue(
                    severity="ERROR",
                    category="MISSING_ARTICLE_REF",
                    source_reg=edge.source_reg,
                    source_date=edge.source_date,
                    source_ref=edge.source_ref,
                    target_reg=t_reg,
                    target_ref=t_ref,
                    evidence="text",
                    message=f"대상 규정에 존재하지 않는 조문 [{t_reg} {t_art}]을 인용하고 있습니다 ({edge.raw_label}).",
                    snippet=edge.snippet,
                )
            )
            continue

        # 조는 존재 -> 세부 항·호·목 레벨 정밀 검증
        if t_ref != t_art:
            if t_ref in graph.deleted_clauses[t_reg]:
                _add(
                    VerificationIssue(
                        severity="ERROR",
                        category="DELETED_SUBCLAUSE_REF",
                        source_reg=edge.source_reg,
                        source_date=edge.source_date,
                        source_ref=edge.source_ref,
                        target_reg=t_reg,
                        target_ref=t_ref,
                        evidence="text",
                        message=f"삭제된 세부 조항 [{t_reg} {t_ref}]을 인용하고 있습니다 ({edge.raw_label}).",
                        snippet=edge.snippet,
                    )
                )
                continue

            if t_ref not in graph.active_clauses[t_reg]:
                jo, hang, ho, mok = parse_clause_hierarchy(t_ref)
                # 관용적 '제X조제1항' (단일 본문 조에 항 번호 ①이 없는 경우) 오탐 방지
                if hang == "1" and jo not in graph.article_has_hang[t_reg]:
                    alt_ref = f"{jo}" + (f"제{ho}호" if ho else "") + (f"{mok}목" if mok else "")
                    if alt_ref in graph.active_clauses[t_reg]:
                        continue
                # 세목/본문 내 인라인 호(예: 제N항제K호 본문이 상위 항에 통합) 체크:
                # 상위 항 자체가 존재하는지 여부로 메시지 정밀화
                _add(
                    VerificationIssue(
                        severity="WARNING",
                        category="MISSING_SUBCLAUSE_REF",
                        source_reg=edge.source_reg,
                        source_date=edge.source_date,
                        source_ref=edge.source_ref,
                        target_reg=t_reg,
                        target_ref=t_ref,
                        evidence="text",
                        message=f"조문 [{t_reg} {t_art}]은 존재하나 세부 항목 [{t_ref}]이 DB에서 확인되지 않습니다 ({edge.raw_label}).",
                        snippet=edge.snippet,
                    )
                )

    # (B) rule.krx.co.kr 공식 링크(krx_official_links) 교차 검증
    stale_links_by_reg: Dict[str, int] = defaultdict(int)
    total_official_checked = 0
    for lk in graph.official_links_raw:
        if lk["link_type"] != "krx_rule" or lk["is_addendum"] != 0:
            continue
        tbid = lk["target_bookid"]
        bm = graph.book_meta.get(tbid)
        if not bm:
            continue
        _, t_reg, t_dt = bm
        if t_reg not in graph.nodes_by_reg:
            continue
        total_official_checked += 1

        cur_latest_bid, cur_latest_dt = graph.latest_book_by_reg.get(t_reg, ("", ""))
        if cur_latest_bid and tbid != cur_latest_bid:
            stale_links_by_reg[lk["regulation_name"]] += 1

        # 조문 지정 앵커(bonN / bonN_M) 검증 (규정명 자체 링크 bon1 제외)
        tanc = lk["target_anchor"]
        ltxt = lk["link_text"]
        m_anc = re.match(r"^bon(\d+)(?:_(\d+))?$", tanc or "")
        if not m_anc:
            continue
        if tanc == "bon1" and "제1조" not in ltxt:
            continue

        t_art = f"제{m_anc.group(1)}조의{m_anc.group(2)}" if m_anc.group(2) else f"제{m_anc.group(1)}조"
        if t_art in graph.deleted_articles[t_reg]:
            _add(
                VerificationIssue(
                    severity="ERROR",
                    category="OFFICIAL_LINK_DELETED",
                    source_reg=lk["regulation_name"],
                    source_date=lk["reg_date"],
                    source_ref=lk["source_ref_no"],
                    target_reg=t_reg,
                    target_ref=t_art,
                    evidence="official_link",
                    message=(
                        f"rule.krx.co.kr 공식 링크('{ltxt}')가 삭제된 조문 [{t_reg} {t_art}]을 가리킵니다 "
                        f"(포털 자동링크 오연결 또는 삭제 미반영 의심, bookid={tbid})."
                    ),
                    snippet=f"anchor={tanc}, link_text='{ltxt}'",
                )
            )
        elif t_art not in graph.active_articles[t_reg]:
            _add(
                VerificationIssue(
                    severity="ERROR",
                    category="OFFICIAL_LINK_MISSING",
                    source_reg=lk["regulation_name"],
                    source_date=lk["reg_date"],
                    source_ref=lk["source_ref_no"],
                    target_reg=t_reg,
                    target_ref=t_art,
                    evidence="official_link",
                    message=(
                        f"rule.krx.co.kr 공식 링크('{ltxt}')가 대상 규정에 존재하지 않는 조문 [{t_reg} {t_art}]을 가리킵니다 "
                        f"(포털 자동링크 오연결 의심, bookid={tbid})."
                    ),
                    snippet=f"anchor={tanc}, link_text='{ltxt}'",
                )
            )

    sev_rank = {"ERROR": 0, "WARNING": 1, "INFO": 2}
    issues.sort(key=lambda i: (sev_rank.get(i.severity, 9), i.source_reg, i.source_ref))

    return {
        "issues": issues,
        "total_text_edges": len(graph.text_edges),
        "total_official_checked": total_official_checked,
        "stale_official_total": sum(stale_links_by_reg.values()),
        "stale_official_by_reg": dict(sorted(stale_links_by_reg.items(), key=lambda kv: -kv[1])),
    }


# ----------------------------------------------------------------------
# 6. 불변식 2: 순환 참조 탐지 (Tarjan SCC + 최단 순환 증인 경로)
# ----------------------------------------------------------------------
def _tarjan_scc(adj: Dict[Tuple[str, str], Set[Tuple[str, str]]]) -> List[List[Tuple[str, str]]]:
    """Iterative-safe Tarjan Strongly Connected Components."""
    index_counter = 0
    indices: Dict[Tuple[str, str], int] = {}
    lowlink: Dict[Tuple[str, str], int] = {}
    stack: List[Tuple[str, str]] = []
    on_stack: Set[Tuple[str, str]] = set()
    sccs: List[List[Tuple[str, str]]] = []

    all_nodes = set(adj.keys())
    for targets in adj.values():
        all_nodes.update(targets)

    for start in sorted(all_nodes):
        if start in indices:
            continue
        # 명시적 콜 스택으로 재귀 한도 회피
        call_stack: List[Tuple[Tuple[str, str], List[Tuple[str, str]], int]] = [
            (start, sorted(adj.get(start, ())), 0)
        ]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, nbrs, idx = call_stack[-1]
            if idx < len(nbrs):
                call_stack[-1] = (v, nbrs, idx + 1)
                w = nbrs[idx]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, sorted(adj.get(w, ())), 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if lowlink[v] == indices[v]:
                    comp: List[Tuple[str, str]] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) >= 2:
                        sccs.append(comp)
                if call_stack:
                    parent_v = call_stack[-1][0]
                    lowlink[parent_v] = min(lowlink[parent_v], lowlink[v])
    return sccs


def _find_shortest_cycle_in_scc(
    scc: Sequence[Tuple[str, str]],
    adj: Dict[Tuple[str, str], Set[Tuple[str, str]]],
) -> List[Tuple[str, str]]:
    """SCC 내부에서 대표 최단 순환 증인 경로 [n0, n1, ..., n0] 추출."""
    scc_set = set(scc)
    best: Optional[List[Tuple[str, str]]] = None
    # 최대 30개 시작점에서 최단 사이클 탐색 (빠르고 결정론적)
    for start in sorted(scc)[:30]:
        q: deque = deque([(start, [start])])
        visited: Set[Tuple[str, str]] = set()
        while q:
            cur, path = q.popleft()
            if best is not None and len(path) >= len(best):
                continue
            for nxt in sorted(adj.get(cur, ())):
                if nxt not in scc_set:
                    continue
                if nxt == start and len(path) >= 2:
                    cand = path + [start]
                    if best is None or len(cand) < len(best):
                        best = cand
                    break
                if nxt not in visited:
                    visited.add(nxt)
                    q.append((nxt, path + [nxt]))
    return best or list(scc[:2]) + [scc[0]]


def verify_circular_dependencies(graph: RegulatoryGraph) -> List[CycleFinding]:
    """조항 단위 인용 그래프에서 Tarjan SCC 기반 순환 참조 고리 탐지."""
    adj: Dict[Tuple[str, str], Set[Tuple[str, str]]] = defaultdict(set)
    for edge in graph.text_edges:
        if edge.target_reg not in graph.nodes_by_reg:
            continue
        if edge.target_base_art not in graph.active_articles[edge.target_reg]:
            continue
        src = (edge.source_reg, edge.source_base_art)
        dst = (edge.target_reg, edge.target_base_art)
        if src != dst:
            adj[src].add(dst)

    sccs = _tarjan_scc(adj)
    findings: List[CycleFinding] = []
    for scc in sccs:
        witness = _find_shortest_cycle_in_scc(scc, adj)
        regs = sorted({n[0] for n in scc})
        has_def_art = any("정의" in (graph.article_titles.get(n, "")) for n in witness[:-1])
        path_labels = [f"{r} {a}" for r, a in witness]

        if len(regs) >= 2:
            ctype = "CROSS_REG_CYCLE"
            sev = "WARNING"
            msg = f"복수 규정({', '.join(regs)}) 간 {len(scc)}개 조항이 순환 참조 SCC를 형성합니다."
        elif has_def_art:
            ctype = "DEFINITION_CYCLE"
            sev = "WARNING"
            msg = f"정의 조항이 포함된 {len(scc)}개 조항 순환 참조 고리가 탐지되었습니다."
        elif len(scc) >= 3:
            ctype = "MULTI_HOP_CYCLE"
            sev = "WARNING"
            msg = f"{regs[0]} 내 {len(scc)}개 조항이 다단계 순환 참조 SCC를 형성합니다."
        else:
            ctype = "MUTUAL_REF"
            sev = "INFO"
            msg = f"{regs[0]} 내 2개 조항 간 상호참조({witness[0][1]} ↔ {witness[1][1]})입니다."

        findings.append(
            CycleFinding(
                severity=sev,
                cycle_type=ctype,
                length=len(scc),
                regulations=regs,
                path=path_labels,
                message=msg,
            )
        )

    type_rank = {"CROSS_REG_CYCLE": 0, "DEFINITION_CYCLE": 1, "MULTI_HOP_CYCLE": 2, "MUTUAL_REF": 3}
    findings.sort(key=lambda f: (type_rank.get(f.cycle_type, 9), -f.length, f.regulations[0]))
    return findings


# ----------------------------------------------------------------------
# 7. 불변식 3: 상위 규정 ↔ 시행세칙 위임·수임 정합성
# ----------------------------------------------------------------------
def verify_delegation_completeness(graph: RegulatoryGraph) -> Dict[str, Any]:
    """
    상위 규정의 '세칙으로 정하는...' 위임 조항과 파트너 시행세칙의 수임(인용) 정합성 검증.
    """
    # 파트너 시행세칙 -> 상위 규정 조문 인용 맵 (텍스트 인용 + 공식 링크 통합)
    impl_map: Dict[Tuple[str, str], Set[str]] = defaultdict(set)  # (parent_reg, parent_base_art) -> {sechik_refs}
    orphan_impls: List[VerificationIssue] = []

    for edge in graph.text_edges:
        if edge.category != "partner":
            continue
        if "시행세칙" in edge.source_reg and "시행세칙" not in edge.target_reg:
            if edge.target_base_art in graph.active_articles[edge.target_reg]:
                impl_map[(edge.target_reg, edge.target_base_art)].add(edge.source_ref)
            else:
                orphan_impls.append(
                    VerificationIssue(
                        severity="ERROR",
                        category="ORPHAN_DELEGATION_IMPL",
                        source_reg=edge.source_reg,
                        source_date=edge.source_date,
                        source_ref=edge.source_ref,
                        target_reg=edge.target_reg,
                        target_ref=edge.target_ref,
                        evidence="text",
                        message=(
                            f"시행세칙 [{edge.source_reg} {edge.source_ref}]이 상위 규정의 삭제/미존재 조문 "
                            f"[{edge.target_reg} {edge.target_base_art}]을 근거로 인용하고 있습니다."
                        ),
                        snippet=edge.snippet,
                    )
                )

    reg_nospace_map = {re.sub(r"\s+", "", r): r for r in graph.nodes_by_reg.keys()}

    # 공식 링크에서도 시행세칙 -> 모규정 수임 보완
    for lk in graph.official_links_raw:
        if lk["link_type"] != "krx_rule" or lk["is_addendum"] != 0:
            continue
        sreg = lk["regulation_name"]
        if "시행세칙" not in sreg:
            continue
        bm = graph.book_meta.get(lk["target_bookid"])
        if not bm:
            continue
        _, treg, _ = bm
        if treg != get_partner_reg(sreg, reg_nospace_map):
            continue
        m_anc = re.match(r"^bon(\d+)(?:_(\d+))?$", lk["target_anchor"] or "")
        if m_anc and not (lk["target_anchor"] == "bon1" and "제1조" not in lk["link_text"]):
            t_art = f"제{m_anc.group(1)}조의{m_anc.group(2)}" if m_anc.group(2) else f"제{m_anc.group(1)}조"
            if t_art in graph.active_articles[treg]:
                impl_map[(treg, t_art)].add(lk["source_ref_no"])

    pair_summaries: List[Dict[str, Any]] = []
    findings: List[DelegationFinding] = []

    parent_regs = sorted(r for r in graph.nodes_by_reg if "시행세칙" not in r)
    for parent_reg in parent_regs:
        partner_reg = get_partner_reg(parent_reg, reg_nospace_map)
        if partner_reg not in graph.nodes_by_reg:
            continue

        # 조 단위로 위임 조항 집계 (같은 조 내 여러 항이 세칙 위임하면 조 단위로 대표 표시 + 최초 위임 항 기록)
        delegated_by_art: Dict[str, ClauseNode] = {}
        for node in graph.nodes_by_reg[parent_reg]:
            if node.is_addendum or node.is_deleted:
                continue
            if _DELEGATION_RE.search(node.content):
                if node.base_article not in delegated_by_art:
                    delegated_by_art[node.base_article] = node

        impl_cnt = 0
        unimpl_cnt = 0
        for base_art, node in sorted(delegated_by_art.items()):
            impl_refs = sorted(impl_map.get((parent_reg, base_art), set()))
            if impl_refs:
                impl_cnt += 1
                st = "IMPLEMENTED"
            else:
                unimpl_cnt += 1
                st = "UNIMPLEMENTED"
            findings.append(
                DelegationFinding(
                    parent_reg=parent_reg,
                    partner_reg=partner_reg,
                    parent_ref=node.ref_no,
                    parent_base_art=base_art,
                    parent_title=node.article_title,
                    status=st,
                    implementing_refs=impl_refs[:10],
                    snippet=node.content[:180],
                )
            )

        total_del = impl_cnt + unimpl_cnt
        cov_pct = round((impl_cnt / total_del) * 100.0, 1) if total_del > 0 else 100.0
        pair_summaries.append({
            "상위규정": parent_reg,
            "시행세칙": partner_reg,
            "위임 조문 수": total_del,
            "세칙 수임 확인": impl_cnt,
            "미수임 의심": unimpl_cnt,
            "위임 커버리지(%)": cov_pct,
        })

    tot_all = sum(p["위임 조문 수"] for p in pair_summaries)
    tot_impl = sum(p["세칙 수임 확인"] for p in pair_summaries)
    overall_cov = round((tot_impl / tot_all) * 100.0, 1) if tot_all > 0 else 100.0

    return {
        "overall_coverage_pct": overall_cov,
        "total_delegated_articles": tot_all,
        "implemented_articles": tot_impl,
        "unimplemented_articles": tot_all - tot_impl,
        "pair_summaries": pair_summaries,
        "findings": findings,
        "orphan_implementations": orphan_impls,
    }


# ----------------------------------------------------------------------
# 8. 불변식 4: 구조적 정합성 (중복 ref_no, 불연속 항 번호, 빈 조문, 본칙/부칙 순서)
# ----------------------------------------------------------------------
def verify_structural_wellformedness(graph: RegulatoryGraph) -> List[VerificationIssue]:
    issues: List[VerificationIssue] = list(graph.addendum_violations)

    for rn, nodes in sorted(graph.nodes_by_reg.items()):
        main_nodes = [n for n in nodes if not n.is_addendum]
        seen_refs: Dict[str, int] = defaultdict(int)
        hangs_by_art: Dict[str, Set[int]] = defaultdict(set)

        for n in main_nodes:
            seen_refs[n.norm_ref] += 1
            if not n.is_deleted and not n.content.strip():
                issues.append(
                    VerificationIssue(
                        severity="WARNING",
                        category="EMPTY_CLAUSE_CONTENT",
                        source_reg=rn,
                        source_date=n.reg_date,
                        source_ref=n.ref_no,
                        target_reg=rn,
                        target_ref=n.ref_no,
                        evidence="structure",
                        message=f"삭제 표시가 아닌 본칙 조항 [{rn} {n.ref_no}]의 본문이 비어 있습니다.",
                    )
                )
            jo, hang, ho, mok = parse_clause_hierarchy(n.norm_ref)
            if hang and hang.isdigit() and not ho and not mok:
                hangs_by_art[jo].add(int(hang))

        for ref_k, cnt in seen_refs.items():
            if cnt > 1:
                issues.append(
                    VerificationIssue(
                        severity="WARNING",
                        category="DUPLICATE_MAIN_REF",
                        source_reg=rn,
                        source_date=graph.reg_dates.get(rn, ""),
                        source_ref=ref_k,
                        target_reg=rn,
                        target_ref=ref_k,
                        evidence="structure",
                        message=f"본칙 내 동일 참조번호 [{rn} {ref_k}]가 {cnt}회 중복 존재합니다.",
                    )
                )

        # 항 번호 연속성 검사 (1..max_hang 중 누락 항 검출; 단 ① 없는 단독 본문 + ②③ 삭제 관용은 제외)
        for art, hnums in sorted(hangs_by_art.items()):
            if not hnums:
                continue
            max_h = max(hnums)
            missing_h = [i for i in range(1, max_h + 1) if i not in hnums]
            if missing_h == [1] and art in graph.active_clauses[rn]:
                # 제1항이 항 기호 없이 조 본문으로 존재하고 ②..N항이 모두 삭제된 합법적 법령 형식
                all_rest_deleted = all(f"{art}제{i}항" in graph.deleted_clauses[rn] for i in hnums if i >= 2)
                if all_rest_deleted:
                    continue
            if missing_h:
                issues.append(
                    VerificationIssue(
                        severity="WARNING",
                        category="DISCONTINUOUS_HANG",
                        source_reg=rn,
                        source_date=graph.reg_dates.get(rn, ""),
                        source_ref=art,
                        target_reg=rn,
                        target_ref=f"{art}제{missing_h[0]}항",
                        evidence="structure",
                        message=(
                            f"[{rn} {art}]의 항 번호(1~{max_h}항) 중 제{', 제'.join(str(x) for x in missing_h)}항이 누락되었습니다 "
                            f"(파싱 누락 또는 원문 오기 의심)."
                        ),
                    )
                )

    return issues


# ----------------------------------------------------------------------
# 9. 불변식 5: 개정 영향도 시뮬레이션 (Pre-Amendment Reachability Proof)
# ----------------------------------------------------------------------
def simulate_amendment_impact(
    graph: RegulatoryGraph,
    target_reg: str,
    target_art: str,
    *,
    max_depth: int = 3,
) -> Dict[str, Any]:
    """
    특정 조항 [target_reg target_art]를 삭제·번호변경·실질개정할 경우
    직접(1-hop) 및 연쇄(2..max_depth-hop)로 영향을 받는 전체 조항 및 증명 경로 산출.
    """
    clean_art = extract_base_article(target_art)
    # 역방향 인접 리스트: (target_reg, target_base_art) -> list of CitationEdge
    rev_edges: Dict[Tuple[str, str], List[CitationEdge]] = defaultdict(list)
    for edge in graph.text_edges:
        if edge.target_reg in graph.nodes_by_reg:
            rev_edges[(edge.target_reg, edge.target_base_art)].append(edge)

    reg_nospace_map = {re.sub(r"\s+", "", r): r for r in graph.nodes_by_reg.keys()}
    root = (target_reg, clean_art)
    partner = get_partner_reg(target_reg, reg_nospace_map)

    visited_art: Set[Tuple[str, str]] = {root}
    queue: deque = deque([(root, 0, [f"{target_reg} {clean_art}"])])
    impact_records: List[Dict[str, Any]] = []
    seen_rec: Set[Tuple[int, str, str]] = set()

    while queue:
        cur_node, depth, chain = queue.popleft()
        if depth >= max_depth:
            continue
        for edge in rev_edges.get(cur_node, []):
            src_node = (edge.source_reg, edge.source_base_art)
            if src_node == cur_node:
                continue
            nxt_depth = depth + 1
            rel_type = (
                "자체 내부" if edge.source_reg == target_reg
                else ("파트너 규정/세칙" if edge.source_reg == partner else "타 규정/타 시장")
            )
            new_chain = [f"{edge.source_reg} {edge.source_ref}"] + chain
            rec_key = (nxt_depth, edge.source_reg, edge.source_ref)
            if rec_key not in seen_rec:
                seen_rec.add(rec_key)
                impact_records.append({
                    "hop": nxt_depth,
                    "구분": rel_type,
                    "영향 규정": edge.source_reg,
                    "영향 조항": edge.source_ref,
                    "인용 표현": edge.raw_label,
                    "파급 경로": " → ".join(new_chain),
                    "본문 요약": edge.snippet[:140],
                })
            if src_node not in visited_art:
                visited_art.add(src_node)
                queue.append((src_node, nxt_depth, [f"{edge.source_reg} {edge.source_base_art}"] + chain))

    impact_records.sort(key=lambda r: (r["hop"], r["구분"], r["영향 규정"], r["영향 조항"]))
    direct = [r for r in impact_records if r["hop"] == 1]
    transitive = [r for r in impact_records if r["hop"] >= 2]
    affected_regs = sorted({r["영향 규정"] for r in impact_records})

    return {
        "target_reg": target_reg,
        "target_art": clean_art,
        "exists_in_db": clean_art in graph.active_articles.get(target_reg, set()),
        "is_currently_deleted": clean_art in graph.deleted_articles.get(target_reg, set()),
        "direct_count": len(direct),
        "transitive_count": len(transitive),
        "total_impact_count": len(impact_records),
        "affected_regulations": affected_regs,
        "records": impact_records,
    }


# ----------------------------------------------------------------------
# 10. 통합 실행 및 Lean 4 형식명세 내보내기
# ----------------------------------------------------------------------
def run_full_verification(
    conn: Any,
    reg_names: Optional[Sequence[str]] = None,
    date_overrides: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """전체 규정 체계에 대해 4대 정적 형식검증을 일괄 실행하고 통합 리포트 반환."""
    graph = build_regulatory_graph(conn, reg_names=reg_names, date_overrides=date_overrides)
    ref_res = verify_reference_integrity(graph)
    cycles = verify_circular_dependencies(graph)
    deleg = verify_delegation_completeness(graph)
    struct_issues = verify_structural_wellformedness(graph)

    all_issues = ref_res["issues"] + struct_issues
    error_cnt = sum(1 for i in all_issues if i.severity == "ERROR")
    warn_cnt = sum(1 for i in all_issues if i.severity == "WARNING")
    text_err_cnt = sum(1 for i in ref_res["issues"] if i.severity == "ERROR" and i.evidence == "text")
    official_err_cnt = sum(1 for i in ref_res["issues"] if i.severity == "ERROR" and i.evidence == "official_link")
    warn_cycles = sum(1 for c in cycles if c.severity == "WARNING")

    total_active_arts = sum(len(s) for s in graph.active_articles.values())
    total_deleted_arts = sum(len(s) for s in graph.deleted_articles.values())
    total_clauses = sum(len([n for n in nl if not n.is_addendum]) for nl in graph.nodes_by_reg.values())

    return {
        "graph": graph,
        "summary": {
            "regulation_count": len(graph.nodes_by_reg),
            "main_clauses_count": total_clauses,
            "active_articles_count": total_active_arts,
            "deleted_articles_count": total_deleted_arts,
            "text_edges_count": ref_res["total_text_edges"],
            "official_links_checked": ref_res["total_official_checked"],
            "stale_official_links": ref_res["stale_official_total"],
            "error_count": error_cnt,
            "warning_count": warn_cnt,
            "text_error_count": text_err_cnt,
            "official_link_error_count": official_err_cnt,
            "cycle_scc_count": len(cycles),
            "cycle_warning_count": warn_cycles,
            "delegation_coverage_pct": deleg["overall_coverage_pct"],
            "unimplemented_delegations": deleg["unimplemented_articles"],
            "structural_issue_count": len(struct_issues),
        },
        "reference_issues": ref_res["issues"],
        "stale_official_by_reg": ref_res["stale_official_by_reg"],
        "cycles": cycles,
        "delegation": deleg,
        "structural_issues": struct_issues,
    }


def _lean_escape(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def export_verification_to_lean4(
    report: Dict[str, Any],
    target_reg: Optional[str] = None,
    max_edges: int = 300,
) -> str:
    """
    선택한 규정(또는 전체 요약)의 조항 상태·참조 엣지·참조 무결성 불변식을
    Lean 4 커널에서 `decide`로 직접 검증 가능한 `.lean` 소스 코드로 내보내기.
    """
    graph: RegulatoryGraph = report["graph"]
    reg_list = [target_reg] if (target_reg and target_reg in graph.nodes_by_reg) else sorted(graph.nodes_by_reg.keys())[:1]
    if not reg_list:
        return "-- No regulations available to export.\n"

    reg = reg_list[0]
    reg_date = graph.reg_dates.get(reg, "")
    active_list = sorted(graph.active_articles.get(reg, set()))
    deleted_list = sorted(graph.deleted_articles.get(reg, set()))

    # 해당 규정의 내부 참조 엣지 (조 단위 중복 제거)
    edge_pairs: List[Tuple[str, str]] = []
    seen_ep: Set[Tuple[str, str]] = set()
    for e in graph.text_edges:
        if e.source_reg == reg and e.target_reg == reg:
            pair = (e.source_base_art, e.target_base_art)
            if pair not in seen_ep:
                seen_ep.add(pair)
                edge_pairs.append(pair)
    edge_pairs.sort()
    truncated = len(edge_pairs) > max_edges
    edge_pairs_export = edge_pairs[:max_edges]

    # 실제 반례(삭제/미존재 조문 참조) 존재 여부 사전 계산
    active_set = set(active_list)
    bad_edges = [(s, t) for s, t in edge_pairs_export if t not in active_set]

    lines = [
        "/-!",
        f"  KRX Regulation Formal Reference Integrity Specification (Lean 4)",
        f"  Regulation : {reg}",
        f"  Effective  : {reg_date}",
        f"  Active Arts: {len(active_list)} | Deleted Arts: {len(deleted_list)} | Internal Edges: {len(edge_pairs_export)}"
        + (f" (truncated from {len(edge_pairs)})" if truncated else ""),
        "  Generated automatically by rule_search Phase 2 Static Verifier.",
        "-/",
        "",
        "namespace KRXRuleVerification",
        "",
        "inductive ArticleStatus where",
        "  | active",
        "  | deleted",
        "  deriving DecidableEq, Repr",
        "",
        "structure ArticleNode where",
        "  id : String",
        "  status : ArticleStatus",
        "  deriving DecidableEq, Repr",
        "",
        "structure RefEdge where",
        "  src : String",
        "  dst : String",
        "  deriving DecidableEq, Repr",
        "",
        "def isActive (nodes : List ArticleNode) (artId : String) : Bool :=",
        "  nodes.any (fun n => n.id == artId && n.status == ArticleStatus.active)",
        "",
        "def isDeleted (nodes : List ArticleNode) (artId : String) : Bool :=",
        "  nodes.any (fun n => n.id == artId && n.status == ArticleStatus.deleted)",
        "",
        "def allRefsValid (nodes : List ArticleNode) (edges : List RefEdge) : Bool :=",
        "  edges.all (fun e => isActive nodes e.dst)",
        "",
        "def noDeletedTargets (nodes : List ArticleNode) (edges : List RefEdge) : Bool :=",
        "  edges.all (fun e => !(isDeleted nodes e.dst))",
        "",
        "def brokenRefs (nodes : List ArticleNode) (edges : List RefEdge) : List RefEdge :=",
        "  edges.filter (fun e => !(isActive nodes e.dst))",
        "",
        "def regulationNodes : List ArticleNode := [",
    ]
    for a in active_list:
        lines.append(f'  {{ id := "{_lean_escape(a)}", status := ArticleStatus.active }},')
    for d in deleted_list:
        lines.append(f'  {{ id := "{_lean_escape(d)}", status := ArticleStatus.deleted }},')
    lines.append("]")
    lines.append("")
    lines.append("def internalRefEdges : List RefEdge := [")
    for s, t in edge_pairs_export:
        lines.append(f'  {{ src := "{_lean_escape(s)}", dst := "{_lean_escape(t)}" }},')
    lines.append("]")
    lines.append("")

    if not bad_edges:
        lines.extend([
            "/-- Formal Proof: Every internal article reference resolves to an active article (zero sorry). -/",
            "theorem internal_reference_integrity :",
            "    allRefsValid regulationNodes internalRefEdges = true := by",
            "  decide",
            "",
            "/-- Formal Proof: No internal reference targets a deleted article (zero sorry). -/",
            "theorem no_deleted_article_targets :",
            "    noDeletedTargets regulationNodes internalRefEdges = true := by",
            "  decide",
        ])
    else:
        lines.append(f"/-- Counterexamples detected ({len(bad_edges)} invalid edges): -/")
        for s, t in bad_edges[:10]:
            lines.append(f"--   BROKEN EDGE: {s} -> {t}")
        lines.extend([
            "theorem reference_integrity_counterexample_exists :",
            "    allRefsValid regulationNodes internalRefEdges = false := by",
            "  decide",
            "",
            "#eval brokenRefs regulationNodes internalRefEdges",
        ])

    lines.extend(["", "end KRXRuleVerification", ""])
    return "\n".join(lines)
