import streamlit as st
import sqlite3
import pandas as pd
import glob
import os
import re
import io
import sys
import datetime
import decimal
import difflib
import html
import json
import math
from pathlib import Path
import unicodedata
import urllib.parse
import warnings
import zipfile
warnings.filterwarnings('ignore', message='.*pandas only supports SQLAlchemy connectable.*')

# pyhwp 라이브러리 내부 모듈 임포트 시도
try:
    import hwp5.hwp5txt
    HAS_PYHWP = True
except ImportError:
    HAS_PYHWP = False

# rule.krx.co.kr 직접 파싱·연혁 동기화 모듈 임포트 시도
try:
    from modules.krx_client import KRXRuleClient, CORE_MARKET_REGULATIONS
    from modules.krx_sync import (
        ensure_krx_metadata_tables,
        sync_krx_regulations,
        sync_single_regulation_history,
        get_krx_sync_summary,
    )
    HAS_KRX_CRAWLER = True
except Exception:
    HAS_KRX_CRAWLER = False
    CORE_MARKET_REGULATIONS = []

# 규정 무결성 정적 형식검증(Phase 2) 모듈 임포트 시도
try:
    from modules.rule_verifier import (
        run_full_verification,
        simulate_amendment_impact,
        export_verification_to_lean4,
    )
    HAS_RULE_VERIFIER = True
except Exception:
    HAS_RULE_VERIFIER = False

# 핵심 규칙 형식검증(Phase 3: Z3/SMT + Lean 4) 모듈 임포트 시도
try:
    from modules.formal_engine import (
        TickBracket,
        SECURITY_TYPES,
        verify_tick_brackets_z3,
        evaluate_price_limit,
        evaluate_circuit_breaker,
        evaluate_voluntary_delisting,
        verify_lean4_files,
        run_phase3_formal_suite,
        FORMAL_DIR,
    )
    HAS_FORMAL_ENGINE = True
except Exception:
    HAS_FORMAL_ENGINE = False
    SECURITY_TYPES = {}
    FORMAL_DIR = Path("formal")

# =========================================================
# 1. 설정 및 상수 정의
# =========================================================
DB_FILE = os.environ.get("KRX_SQLITE_DB", "regulation_master.db")
DATA_DIR = "규정"

MENU_NAMES = {
    "1": "1. 규정 목록 확인",
    "2": "2. 개정 일자 확인",
    "3": "3. 규정 전체 조회",
    "4": "4. 조항 히스토리 추적",
    "5": "5. 조항 상세 조회",
    "6": "6. 통합 키워드 검색",
    "7": "7. 조항 인용(역참조) 검색",
    "8": "8. 시장 간 규정 비교",
    "9": "9. 규정 무결성 정적 검증",
    "10": "10. 핵심 규칙 형식검증 (Z3·Lean 4)",
}

PREFERRED_REG_NAME = "유가증권시장 업무규정"
DEFAULT_ART_NO = "제20조의2"

# ----------------------------------------------------------------------
# 원문자(①~㊿, 1~50항) 상호 호환 및 HWP 깨진 특수문자 복원 테이블
# ----------------------------------------------------------------------
_CIRCLED_CHARS = "①-⑳㉑-㉟㊱-㊿"

CIRCLED_TO_ARABIC = {}
for _i in range(1, 21):
    CIRCLED_TO_ARABIC[chr(0x245F + _i)] = str(_i)          # ①(0x2460)~⑳(0x2473)
for _i in range(21, 36):
    CIRCLED_TO_ARABIC[chr(0x3251 + (_i - 21))] = str(_i)   # ㉑(0x3251)~㉟(0x325F)
for _i in range(36, 51):
    CIRCLED_TO_ARABIC[chr(0x32B1 + (_i - 36))] = str(_i)   # ㊱(0x32B1)~㊿(0x32BF)
ARABIC_TO_CIRCLED = {v: k for k, v in CIRCLED_TO_ARABIC.items()}

# pyhwp(hwp5txt) 구형 HNC 문자표 변환 시 발생하는 깨진 원문자·기호 정밀 복원 맵
_HWP_GARBLED_CHAR_MAP = str.maketrans({
    "\U000f0850": "(",
    "\U000f0851": ")",
    "\U000f02b2": "※",
    "\u07e8": "·",   # ߨ -> · (예: 취득·처분)
    "\u07eb": "·",   # ߫ -> · (예: 임·직원)
    "\u30fb": "·",   # ・ -> ·
    "\u07dd": "-",   # ߝ -> - (예: 공모가격 - 취득가격)
    "\u00f6": "⑯",  # ö -> ⑯
    "\u09a6": "⑰",  # দ -> ⑰
    "\u09a7": "⑱",  # ধ -> ⑱
    "\u09a8": "⑲",  # ন -> ⑲
    "\u09a9": "⑳",  # \u09a9 -> ⑳
    "\u0cb3": "㉑",  # ಳ -> ㉑
    "\u0cb4": "㉒",  # \u0cb4 -> ㉒
    "\u0cb5": "㉓",  # ವ -> ㉓
    "\u0cb6": "㉔",  # ಶ -> ㉔
    "\u0cb7": "㉕",  # ಷ -> ㉕
    "\u0cb8": "㉖",  # ಸ -> ㉖
    "\u0cb9": "㉗",  # ಹ -> ㉗
    "\u0cba": "㉘",
    "\u0cbb": "㉙",
})

_HWP_GARBLED_RE = re.compile("[" + "".join(re.escape(chr(_k)) for _k in _HWP_GARBLED_CHAR_MAP) + "]")

def repair_hwp_garbled_text(text: str) -> str:
    """pyhwp HNC 코드표 매핑 오류로 깨진 원문자(⑯~㉙) 및 수식 괄호·기호를 표준 유니코드로 복원"""
    if not text:
        return ""
    s = text if type(text) is str else str(text)
    return s.translate(_HWP_GARBLED_CHAR_MAP) if _HWP_GARBLED_RE.search(s) else s

# ----------------------------------------------------------------------
# TXT 파싱용 정규표현식 상수 (1~50항 전 구간 지원)
# ----------------------------------------------------------------------
ARTICLE_ID_PATTERN = re.compile(r"^(제\d+조(?:의\d+)?)")
HO_PATTERN = re.compile(r"(^|\n)\s*(\d+(?:의\d+)*)\.\s*", re.MULTILINE)
HANG_PATTERN = re.compile(rf"(^|\n)\s*([{_CIRCLED_CHARS}])", re.MULTILINE)
MOK_PATTERN = re.compile(r"(^|\n)\s*([가-하])\.\s*", re.MULTILINE)
CHAPTER_PATTERN = re.compile(r"^제(\d+)장\s*(.+)")
SECTION_PATTERN = re.compile(r"^제(\d+)절\s*(.+)")

def to_circled_hang(s: str) -> str:
    """아라비아 숫자 항(제1항~제50항)을 원문자 항(제①항~제㊿항)으로 변환"""
    def _repl(m):
        prefix = m.group(1) or ""
        num = m.group(2)
        suffix = m.group(3) or ""
        if num in ARABIC_TO_CIRCLED:
            return f"{prefix}{ARABIC_TO_CIRCLED[num]}{suffix}"
        return m.group(0)
    return re.sub(r"(제\s*)?(\d{1,2})(\s*항)", _repl, s)

def to_arabic_hang(s: str) -> str:
    """원문자 항(제①항~제㊿항)을 아라비아 숫자 항(제1항~제50항)으로 변환"""
    def _repl(m):
        prefix = m.group(1) or ""
        char = m.group(2)
        suffix = m.group(3) or ""
        return f"{prefix}{CIRCLED_TO_ARABIC.get(char, char)}{suffix}"
    return re.sub(rf"(제\s*)?([{_CIRCLED_CHARS}])(\s*항)?", _repl, repair_hwp_garbled_text(s))

def normalize_art_input(text: str) -> str:
    """
    조항 번호 입력 스마트 정규화:
    - 하이픈 표기 보정: '20-2', '제20-2조' -> '제20조의2'
    - 접두어 보정: '20조' -> '제20조'
    - 가지조항 보정: '20조2', '제20조2', '제20조 2' -> '제20조의2'
    - 항/호/목 띄어쓰기 및 접두어 보정: '20조 1항 2호' -> '제20조제1항제2호'
    """
    s = repair_hwp_garbled_text(text).strip() if text else ""
    if not s:
        return ""
    m_hyph = re.match(r'^제?(\d+)-(\d+)조?(.*)$', s)
    if m_hyph:
        s = f"제{m_hyph.group(1)}조의{m_hyph.group(2)}{m_hyph.group(3)}"
    if not s.startswith("제") and re.match(r"^\d+조", s):
        s = f"제{s}"
    s = re.sub(r'^(제\d+조)\s*(\d+)(?!\d*항)', r'\1의\2', s)
    s = re.sub(r'^(제\d+조)\s*의\s*(\d+)', r'\1의\2', s)
    s = re.sub(r'(제\d+조(?:의\d+)?)\s*(\d+)항', r'\1제\2항', s)
    s = re.sub(rf'(제\d+조(?:의\d+)?)\s*(제?[{_CIRCLED_CHARS}\d]+항)', r'\1\2', s)
    s = re.sub(r'(항)\s*(\d+)호', r'\1제\2호', s)
    s = re.sub(r'(항)\s*(제\d+호)', r'\1\2', s)
    s = re.sub(r'(호(?:의\d+)?)\s*([가-하])목', r'\1\2목', s)
    return s

def normalize_article_query(text: str) -> str:
    """조항 번호 전용 입력창(메뉴 4, 5, 7)용 정규화: 순수 숫자('20')도 '제20조'로 자동 보정"""
    s = repair_hwp_garbled_text(text).strip() if text else ""
    if not s:
        return ""
    if re.match(r"^\d+$", s):
        return f"제{s}조"
    return normalize_art_input(s)

def parse_quick_jump_command(cmd: str, reg_names: list, fallback_reg: str = "") -> tuple:
    """
    사이드바 빠른 이동 명령어 파서:
    - 예: '유가 업무 20-2' -> ('유가증권시장 업무규정', '제20조의2')
    - 예: '코스닥 상장 세칙 12' -> ('코스닥시장 상장규정 시행세칙', '제12조')
    - 예: '20-2' 또는 '제25조' -> (fallback_reg, '제20조의2' / '제25조')
    """
    raw = (cmd or "").strip()
    if not raw:
        return None, None
    tokens = raw.split()
    # 마지막 토큰(또는 뒤쪽 조항 표현) 분리
    m_art_tail = re.search(r'(제?\d+(?:-\d+|조(?:\s*의\s*\d+)?.*)?)$', raw)
    if not m_art_tail:
        return None, None
    art_raw = m_art_tail.group(1).strip()
    reg_hint = raw[:m_art_tail.start()].strip()
    norm_art = normalize_article_query(art_raw)
    if not norm_art:
        return None, None

    if not reg_hint:
        chosen = fallback_reg if fallback_reg in reg_names else (reg_names[0] if reg_names else None)
        return chosen, norm_art

    # 규정 약칭 매칭: '유가'->'유가증권시장', '세칙' 유무 구분, 모든 힌트 토큰 포함 점수 계산
    hint_expanded = (
        reg_hint.replace("유가 ", "유가증권시장 ")
        .replace("코스닥 ", "코스닥시장 ")
        .replace("코넥스 ", "코넥스시장 ")
        .replace("파생 ", "파생상품시장 ")
        .replace("청산 ", "청산결제 ")
    )
    hint_tokens = hint_expanded.split()
    wants_rule = any("세칙" in t for t in hint_tokens)

    best_reg = None
    best_score = -1
    for r in reg_names:
        is_r_rule = "세칙" in r
        if wants_rule != is_r_rule:
            continue
        score = sum(2 if t in r else 0 for t in hint_tokens)
        if all(t in r or (t == "유가" and "유가증권" in r) or (t == "파생" and "파생상품" in r) for t in tokens[:-1]):
            score += 5
        if score > best_score and score > 0:
            best_score = score
            best_reg = r

    if not best_reg:
        for r in reg_names:
            score = sum(1 for t in hint_tokens if t in r)
            if score > best_score and score > 0:
                best_score = score
                best_reg = r

    return (best_reg or fallback_reg), norm_art

def extract_base_article(ref_no: str) -> str:
    """'제20조의2제①항제1호' -> '제20조의2'처럼 기본 조 번호 추출"""
    if not ref_no:
        return ""
    m = re.match(r'^(제\d+조(?:의\d+)?)', ref_no.strip())
    return m.group(1) if m else ref_no.strip()

def get_parent_clause_refs(ref_no: str) -> list:
    """'제2조제④항제3호' -> ['제2조제4항', '제2조']처럼 가까운 순으로 상위 조항 목록 반환."""
    if not ref_no:
        return []
    ar = to_arabic_hang(re.sub(r"\s+", "", normalize_article_query(str(ref_no))))
    parts = re.findall(r'제\d+조(?:의\d+)?|제?\d+항|제?\d+호(?:의\d+)?|[가-하]목', ar)
    if len(parts) <= 1 or "".join(parts) != ar:
        base = extract_base_article(ar)
        return [base] if (base and base != ar) else []
    return ["".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)]

def natural_ref_sort_key(ref_no: str) -> tuple:
    """법령 조항을 자연 순서(제1조 -> 제2조 -> 제2조의2 -> 제10조, 제1호 -> 제2호 -> 제10호)로 정렬하기 위한 키"""
    if not ref_no:
        return (999999, 0, 0, 0, 0, 0, "")
    ar = to_arabic_hang(str(ref_no))
    m_art = re.search(r'제(\d+)조(?:의(\d+))?', ar)
    art_n = int(m_art.group(1)) if m_art else 999999
    art_sub = int(m_art.group(2)) if (m_art and m_art.group(2)) else 0
    m_hang = re.search(r'제?(\d+)항', ar)
    hang_n = int(m_hang.group(1)) if m_hang else 0
    m_ho = re.search(r'제?(\d+)호(?:의(\d+))?', ar)
    ho_n = int(m_ho.group(1)) if m_ho else 0
    ho_sub = int(m_ho.group(2)) if (m_ho and m_ho.group(2)) else 0
    m_mok = re.search(r'([가-하])목', ar)
    mok_n = ord(m_mok.group(1)) if m_mok else 0
    return (art_n, art_sub, hang_n, ho_n, ho_sub, mok_n, str(ref_no))

def format_date_kr(d: str) -> str:
    """'20260914' -> '2026-09-14' 가독성 포맷"""
    s = str(d or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s

# =========================================================
# 신구대조표 및 변경 감지 유틸리티
# =========================================================
_REV_TAG_RE = re.compile(
    r'(?:<\s*(?:개정|신설|전문개정|타법개정|일부개정)[^>]*>|'
    r'\[\s*(?:본조신설|전문개정|제목개정|본항신설|본호신설)[^\]]*\])'
)

def strip_revision_tags(text: str) -> str:
    """조문 끝이나 중간의 '<개정 2026. 9. 9.>', '[본조신설 ...]' 등 연혁 부기 태그만 제거"""
    if not text:
        return ""
    return _REV_TAG_RE.sub("", text).strip()

def is_deleted_clause(title: str, content: str) -> bool:
    """'제34조의2 삭제 <2026. 9. 9.>' 등 삭제 조항 여부 판별"""
    if (title or "").strip() == "삭제":
        return True
    c = repair_hwp_garbled_text(content or "").strip()
    return bool(re.match(rf'^(?:제\d+조(?:의\d+)?|[{_CIRCLED_CHARS}]|\d+(?:의\d+)?\.|[가-하]\.)?\s*삭제\s*(?:<|$)', c))

def normalize_comparable_text(text: str, ignore_revision_tags: bool = False) -> str:
    """
    조항 개정 비교를 위한 정규화:
    - HWP 깨진 특수문자 복원 후 비교
    - 띄어쓰기(공백, 줄바꿈) 및 마침표(.), 쉼표(,), 따옴표 등 단순 문장부호 유무 무시
    - ignore_revision_tags=True 시 '<개정 ...>' 연혁 부기만의 차이도 무시
    """
    if not text:
        return ""
    t = repair_hwp_garbled_text(text)
    if ignore_revision_tags:
        t = strip_revision_tags(t)
    t = t.replace('“', '"').replace('”', '"').replace('‘', "'").replace('’', "'")
    t = t.replace('（', '(').replace('）', ')').replace('＜', '<').replace('＞', '>')
    return re.sub(r'[\s\.\,·~;:\'\"]', '', t)

def is_substantive_change(old_text: str, new_text: str, ignore_revision_tags: bool = False) -> bool:
    """두 텍스트 사이에 단순 띄어쓰기·마침표 유무를 넘어선 실질적 내용 변경이 있는지 판별"""
    if old_text is None or new_text is None:
        return old_text != new_text
    return (
        normalize_comparable_text(old_text, ignore_revision_tags=ignore_revision_tags)
        != normalize_comparable_text(new_text, ignore_revision_tags=ignore_revision_tags)
    )

def generate_inline_diff_html(old_text: str, new_text: str) -> str:
    """
    이전 텍스트와 현재 텍스트의 어절/단어 단위 실질 변경 사항을 시각화하는 인라인 Diff HTML 생성.
    단순 띄어쓰기나 마침표(.) 유무, HWP 인코딩 복원 전후 차이는 변경으로 강조하지 않고 자연스럽게 유지합니다.
    """
    del_style = "background-color: rgba(248, 81, 73, 0.22); color: #d1242f; text-decoration: line-through; padding: 1px 4px; border-radius: 3px; margin: 0 1px;"
    ins_style = "background-color: rgba(46, 160, 67, 0.22); color: #1a7f37; text-decoration: none; font-weight: 600; padding: 1px 4px; border-radius: 3px; margin: 0 1px;"

    old_clean = repair_hwp_garbled_text(old_text) if old_text else ""
    new_clean = repair_hwp_garbled_text(new_text) if new_text else ""

    if not old_clean and not new_clean:
        return ""
    if not old_clean:
        return f'<ins style="{ins_style}">{html.escape(new_clean)}</ins>'
    if not new_clean:
        return f'<del style="{del_style}">{html.escape(old_clean)}</del>'

    token_pattern = re.compile(r'[가-힣\w]+|[^\w\s]|\s+')
    old_tokens = token_pattern.findall(old_clean)
    new_tokens = token_pattern.findall(new_clean)

    matcher = difflib.SequenceMatcher(None, old_tokens, new_tokens)
    result = []

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        old_chunk = "".join(old_tokens[i1:i2])
        new_chunk = "".join(new_tokens[j1:j2])

        if tag == 'equal':
            result.append(html.escape(new_chunk))
        elif normalize_comparable_text(old_chunk) == normalize_comparable_text(new_chunk):
            result.append(html.escape(new_chunk))
        elif tag == 'delete':
            result.append(f'<del style="{del_style}">{html.escape(old_chunk)}</del>')
        elif tag == 'insert':
            result.append(f'<ins style="{ins_style}">{html.escape(new_chunk)}</ins>')
        elif tag == 'replace':
            result.append(f'<del style="{del_style}">{html.escape(old_chunk)}</del>')
            result.append(f'<ins style="{ins_style}">{html.escape(new_chunk)}</ins>')

    return "".join(result)

def render_diff_box_html(diff_html: str) -> str:
    """라이트/다크 모드 양쪽에서 선명하게 보이는 Diff 박스 래퍼"""
    return (
        "<div class='rule-diff-box' style="
        "'background-color:#f8f9fa; color:#1f2328; padding:12px 14px; "
        "border-radius:8px; border:1px solid #d0d7de; margin-bottom:8px; "
        "line-height:1.7; font-size:0.95rem;'>"
        f"{diff_html}</div>"
    )

# =========================================================
# 복합 검색어 파서 및 엑셀 다운로드 유틸리티
# =========================================================
def parse_search_query(query_str: str):
    """
    검색어 문자열을 분석하여 (or_groups, not_terms) 반환.
    - or_groups: OR(|)로 구분된 그룹들의 리스트. 각 그룹은 AND(공백) 조건 단어들의 리스트.
    - not_terms: 제외(-)할 단어들의 리스트.
    예: '공매도 호가 | 거래정지 -세칙'
      -> or_groups: [['공매도', '호가'], ['거래정지']]
      -> not_terms: ['세칙']
    """
    not_terms = []
    raw_tokens = query_str.strip().split()
    clean_tokens = []
    for tok in raw_tokens:
        if tok.startswith("-") and len(tok) > 1:
            not_terms.append(tok[1:])
        else:
            clean_tokens.append(tok)

    clean_query = " ".join(clean_tokens)
    if not clean_query:
        return [], not_terms

    or_parts = [p.strip() for p in clean_query.split("|") if p.strip()]
    or_groups = []
    for part in or_parts:
        and_terms = part.split()
        if and_terms:
            or_groups.append(and_terms)

    return or_groups, not_terms

_ILLEGAL_XML_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
_EXCEL_MAX_CELL_CHARS = 32767
_EXCEL_MAX_DATA_ROWS = 1048575
_EXCEL_CLEAN_MAP = dict(_HWP_GARBLED_CHAR_MAP)
for _cp in list(range(0x00, 0x09)) + [0x0b, 0x0c] + list(range(0x0e, 0x20)):
    _EXCEL_CLEAN_MAP[_cp] = None
_EXCEL_CLEAN_RE = re.compile("[" + "".join(re.escape(chr(_k)) for _k in _EXCEL_CLEAN_MAP) + "]")

_OOXML_TEXT_MAP = {
    _k: (
        _v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if isinstance(_v, str)
        else None
    )
    for _k, _v in _EXCEL_CLEAN_MAP.items()
}
_OOXML_TEXT_MAP.update({ord("&"): "&amp;", ord("<"): "&lt;", ord(">"): "&gt;", ord("\r"): None})
_OOXML_NEEDS_ESC_RE = re.compile("[" + "".join(re.escape(chr(_k)) for _k in _OOXML_TEXT_MAP) + "]")
_EXCEL_EPOCH = datetime.datetime(1899, 12, 30)
_EXCEL_DATE_EPOCH = datetime.date(1899, 12, 30)
_EXCEL_LEAP_BUG_DATE = datetime.date(1900, 3, 1)
_OOXML_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
    '</Relationships>'
).encode("utf-8")
_OOXML_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="3">'
    '<numFmt numFmtId="164" formatCode="yyyy-mm-dd hh:mm:ss"/>'
    '<numFmt numFmtId="165" formatCode="yyyy-mm-dd"/>'
    '<numFmt numFmtId="166" formatCode="hh:mm:ss"/>'
    '</numFmts>'
    '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="4">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '</cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
).encode("utf-8")
try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    _KST = _ZoneInfo("Asia/Seoul")
except Exception:
    _KST = datetime.timezone(datetime.timedelta(hours=9))


def _excel_col_letter(idx: int) -> str:
    """0-based 컬럼 인덱스를 엑셀 열 문자(A, B, ..., Z, AA, ...)로 변환."""
    chars = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(65 + rem))
    return "".join(reversed(chars))


def _clean_excel_text(text: str) -> str:
    cleaned = text.translate(_EXCEL_CLEAN_MAP) if _EXCEL_CLEAN_RE.search(text) else text
    if len(cleaned) > _EXCEL_MAX_CELL_CHARS:
        return cleaned[:_EXCEL_MAX_CELL_CHARS]
    return cleaned


def _format_ooxml_str_cell(ref: str, text: str) -> str:
    s = _clean_excel_text(text) if len(text) > _EXCEL_MAX_CELL_CHARS else text
    esc = s.translate(_OOXML_TEXT_MAP) if _OOXML_NEEDS_ESC_RE.search(s) else s
    if esc and (esc[0].isspace() or esc[-1].isspace() or "\n" in esc or "\t" in esc):
        return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{esc}</t></is></c>'
    return f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>'


def _format_ooxml_cell(ref: str, val) -> str:
    """비문자열/특수 셀 값을 OOXML <c> XML 조각으로 변환 (빈 셀은 빈 문자열 반환)."""
    if val is None or val is pd.NaT or val is pd.NA:
        return ""
    if isinstance(val, bool):
        return f'<c r="{ref}" t="b"><v>{"1" if val else "0"}</v></c>'
    if isinstance(val, int):
        return f'<c r="{ref}"><v>{val}</v></c>'
    if isinstance(val, float):
        return f'<c r="{ref}"><v>{val!r}</v></c>' if math.isfinite(val) else ""
    if isinstance(val, datetime.datetime):
        dt = val.astimezone(_KST).replace(tzinfo=None) if val.tzinfo is not None else val
        delta = dt - _EXCEL_EPOCH
        serial = delta.days + (delta.seconds + delta.microseconds / 1_000_000.0) / 86400.0
        if dt.date() < _EXCEL_LEAP_BUG_DATE:
            serial -= 1.0
        return f'<c r="{ref}" s="1"><v>{serial:.12f}</v></c>'
    if isinstance(val, datetime.date):
        serial = (val - _EXCEL_DATE_EPOCH).days - (1 if val < _EXCEL_LEAP_BUG_DATE else 0)
        return f'<c r="{ref}" s="2"><v>{serial}</v></c>'
    if isinstance(val, datetime.time):
        frac = (val.hour * 3600 + val.minute * 60 + val.second + val.microsecond / 1_000_000.0) / 86400.0
        return f'<c r="{ref}" s="3"><v>{frac:.12f}</v></c>'
    if isinstance(val, decimal.Decimal):
        return f'<c r="{ref}"><v>{val}</v></c>' if val.is_finite() else ""
    if isinstance(val, (bytes, bytearray, memoryview)):
        return _format_ooxml_str_cell(ref, bytes(val).decode("utf-8", errors="replace"))
    if isinstance(val, (dict, list, tuple, set)):
        return _format_ooxml_str_cell(ref, json.dumps(val, ensure_ascii=False, default=str))
    return _format_ooxml_str_cell(ref, str(val))


def _sanitize_excel_cell(val):
    """단일 셀 값을 openpyxl이 안전하게 기록할 수 있는 형태로 변환."""
    if val is None or val is pd.NaT or val is pd.NA:
        return None
    if isinstance(val, str):
        return _clean_excel_text(val)
    if isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, datetime.datetime):
        if val.tzinfo is not None:
            return val.astimezone(_KST).replace(tzinfo=None)
        return val
    if isinstance(val, (datetime.date, datetime.time)):
        return val.replace(tzinfo=None) if getattr(val, "tzinfo", None) is not None else val
    if isinstance(val, decimal.Decimal):
        return val if val.is_finite() else None
    if isinstance(val, (bytes, bytearray, memoryview)):
        return _clean_excel_text(bytes(val).decode("utf-8", errors="replace"))
    if isinstance(val, (dict, list, tuple, set)):
        return _clean_excel_text(json.dumps(val, ensure_ascii=False, default=str))
    return _clean_excel_text(str(val))


def _make_unique_sheet_name(raw_name: str, used_lower: set, suffix: str = "") -> str:
    """엑셀 시트명 제약(금지문자, 앞뒤 따옴표, 31자, 대소문자 무시 중복)을 만족하도록 정규화."""
    base = re.sub(r'[:\\/*?\[\]]', '_', str(raw_name or "")).strip("'") or "Sheet"
    max_base = max(1, 31 - len(suffix))
    candidate = f"{base[:max_base].rstrip(chr(39)) or 'Sheet'}{suffix}"[:31]
    if candidate.lower() not in used_lower:
        used_lower.add(candidate.lower())
        return candidate
    idx = 2
    while True:
        tag = f"{suffix}_{idx}" if suffix else f"_{idx}"
        max_len = max(1, 31 - len(tag))
        alt = f"{base[:max_len].rstrip(chr(39)) or 'Sheet'}{tag}"[:31]
        if alt.lower() not in used_lower:
            used_lower.add(alt.lower())
            return alt
        idx += 1


def _sanitize_df_for_excel(df: pd.DataFrame) -> pd.DataFrame:
    """
    openpyxl 엑셀 내보내기 안전화:
    - PostgreSQL TIMESTAMPTZ 등 타임존 포함 datetime 컬럼의 타임존 제거 (ValueError 방지)
    - HWP 파싱 잔여 제어문자(IllegalCharacterError) 제거 및 32,767자 상한 적용
    - pandas 2.x object 및 pandas 3.x StringDtype 모두 지원
    """
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    for col in out.columns:
        dtype = out[col].dtype
        if isinstance(dtype, pd.DatetimeTZDtype):
            out[col] = out[col].dt.tz_convert(_KST).dt.tz_localize(None)
        elif dtype == object or pd.api.types.is_string_dtype(dtype):
            out[col] = out[col].map(_sanitize_excel_cell)
    return out

def _write_formatted_sheet(writer, df: pd.DataFrame, sheet_name: str):
    """엑셀 시트 기록 및 자동 열 너비/줄바꿈 서식 적용"""
    safe_name = re.sub(r'[:\\/*?\[\]]', '_', sheet_name)[:31] or "Sheet"
    clean_df = _sanitize_df_for_excel(df)
    clean_df.to_excel(writer, sheet_name=safe_name, index=False)
    try:
        from openpyxl.styles import Alignment, Font
        ws = writer.sheets[safe_name]
        # 헤더 볼드 & 고정
        ws.freeze_panes = "A2"
        for cell in ws[1]:
            cell.font = Font(bold=True)
        # 컬럼 너비 자동 조정 (내용 컬럼 및 병렬대조 컬럼은 고정 폭 + 줄바꿈)
        for col_idx, col_name in enumerate(clean_df.columns, start=1):
            col_letter = ws.cell(row=1, column=col_idx).column_letter
            is_wide_col = (
                any(k in str(col_name) for k in ("내용", "content", "개정 전", "개정 후"))
                or (safe_name == "시장간병렬대조표" and str(col_name) != "순번")
            )
            if is_wide_col:
                ws.column_dimensions[col_letter].width = 58 if safe_name == "시장간병렬대조표" else 65
                for r_idx in range(2, min(len(clean_df) + 2, 5000)):
                    ws.cell(row=r_idx, column=col_idx).alignment = Alignment(wrap_text=True, vertical="top")
            else:
                sample_lens = [len(str(col_name))] + [
                    len(str(v)) for v in clean_df[col_name].head(100).tolist() if v is not None
                ]
                ws.column_dimensions[col_letter].width = min(max(sample_lens) + 4, 34)
    except Exception:
        pass

def export_dataframe_to_excel(df: pd.DataFrame, sheet_name: str = "검색결과") -> bytes:
    """단일 DataFrame을 서식이 적용된 엑셀(.xlsx) 바이너리 스트림으로 변환"""
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        if df is not None and not df.empty:
            _write_formatted_sheet(writer, df, sheet_name)
        else:
            _write_formatted_sheet(writer, pd.DataFrame([{"안내": "데이터가 없습니다."}]), "결과없음")
    return output.getvalue()

def export_menu7_to_excel(
    df_target: pd.DataFrame,
    results_internal: list,
    results_partner: list,
    results_external: list,
    target_reg: str,
    clean_art: str,
    partner_reg_name: str,
    outgoing_list: list = None
) -> bytes:
    """메뉴 7 역참조·정방향 분석 결과를 다중 시트 엑셀(.xlsx) 파일로 변환"""
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        has_sheet = False
        if df_target is not None and not df_target.empty:
            _write_formatted_sheet(writer, df_target, "관심조항원문")
            has_sheet = True
        if results_internal:
            df_int = pd.DataFrame([r["row"] if isinstance(r, dict) else (r[0] if isinstance(r, (tuple, list)) else r) for r in results_internal])
            _write_formatted_sheet(writer, df_int, "내부참조")
            has_sheet = True
        if results_partner:
            df_part = pd.DataFrame([r["row"] if isinstance(r, dict) else (r[0] if isinstance(r, (tuple, list)) else r) for r in results_partner])
            _write_formatted_sheet(writer, df_part, "파트너참조")
            has_sheet = True
        if results_external:
            df_ext = pd.DataFrame([r["row"] if isinstance(r, dict) else (r[0] if isinstance(r, (tuple, list)) else r) for r in results_external])
            _write_formatted_sheet(writer, df_ext, "타규정참조")
            has_sheet = True
        if outgoing_list:
            df_out = pd.DataFrame([
                {"구분/접두어": o["prefix"], "인용 조항": o["clause"], "대상 규정(추정)": o.get("resolved_reg") or "-", "원문 표기": o["raw"]}
                for o in outgoing_list
            ])
            _write_formatted_sheet(writer, df_out, "정방향인용")
            has_sheet = True
        if not has_sheet:
            _write_formatted_sheet(writer, pd.DataFrame([{"안내": "검색 결과가 없습니다."}]), "결과없음")
    return output.getvalue()

def export_revision_diff_to_excel(diff_items: list, reg_name: str, old_date: str, new_date: str) -> bytes:
    """두 개정일 간 신구대조표 비교 결과를 엑셀(.xlsx)로 변환"""
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        summary_df = pd.DataFrame([
            {"항목": "규정명", "값": reg_name},
            {"항목": "비교 기준(구법)", "값": old_date},
            {"항목": "비교 대상(신법)", "값": new_date},
            {"항목": "신설 조항 수", "값": sum(1 for x in diff_items if x["status"] == "신설")},
            {"항목": "변경 조항 수", "값": sum(1 for x in diff_items if x["status"] == "변경")},
            {"항목": "삭제 조항 수", "값": sum(1 for x in diff_items if x["status"] == "삭제")},
        ])
        _write_formatted_sheet(writer, summary_df, "개정요약")
        if diff_items:
            detail_df = pd.DataFrame([
                {
                    "변경구분": x["status"],
                    "조항": x["label"],
                    "조명": x["title"],
                    f"개정 전 ({old_date})": x["old_content"] or "",
                    f"개정 후 ({new_date})": x["new_content"] or "",
                }
                for x in diff_items
            ])
            _write_formatted_sheet(writer, detail_df, "신구대조표")
    return output.getvalue()

def export_market_comparison_to_excel(comp_data: dict, topic_kw: str) -> bytes:
    """메뉴 8: 시장 간 규정 비교 결과를 요약·병렬대조·상세목록 다중 시트 엑셀(.xlsx)로 변환"""
    output = io.BytesIO()
    selected_regs = comp_data.get("selected_regs", [])
    latest_dates = comp_data.get("latest_dates", {})
    by_reg = comp_data.get("by_reg", {})

    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        summary_rows = []
        flat_rows = []
        col_blocks = {}
        max_len = 0

        for r_name in selected_regs:
            r_date = latest_dates.get(r_name, "-")
            groups = by_reg.get(r_name, [])
            clause_cnt = sum(len(g["clauses"]) for g in groups)
            summary_rows.append({
                "규정명": r_name,
                "최신 개정일자": r_date,
                "비교 주제어": topic_kw,
                "매칭 조(Article) 수": len(groups),
                "매칭 세부조항 수": clause_cnt,
            })
            blocks = []
            for g in groups:
                header = f"[{g['base_art']}] {g['title']}" if g["title"] else f"[{g['base_art']}]"
                lines = [header]
                for c in g["clauses"]:
                    lines.append(f"  • {c['ref_no']}: {repair_hwp_garbled_text(c['content'])}")
                    flat_rows.append({
                        "규정명": r_name,
                        "시행일자": r_date,
                        "구분": "부칙" if g.get("is_addendum") else "본칙",
                        "기본조항": g["base_art"],
                        "조명": g["title"],
                        "일치유형": "조명 일치" if g.get("matched_in_title") else "본문 일치",
                        "세부조항": c["ref_no"],
                        "내용": repair_hwp_garbled_text(c["content"]),
                    })
                blocks.append("\n".join(lines))
            col_hdr = f"{r_name} ({r_date})"
            col_blocks[col_hdr] = blocks
            if len(blocks) > max_len:
                max_len = len(blocks)

        _write_formatted_sheet(writer, pd.DataFrame(summary_rows), "비교요약")

        if max_len > 0:
            side_rows = []
            for i in range(max_len):
                row_obj = {"순번": i + 1}
                for col_hdr, blk_list in col_blocks.items():
                    row_obj[col_hdr] = blk_list[i] if i < len(blk_list) else ""
                side_rows.append(row_obj)
            _write_formatted_sheet(writer, pd.DataFrame(side_rows), "시장간병렬대조표")

        if flat_rows:
            _write_formatted_sheet(writer, pd.DataFrame(flat_rows), "전체세부조항")

    return output.getvalue()

def get_hang_variants(text: str) -> list:
    """입력된 조항/키워드에 대해 원문자(①~㊿)/숫자(1~50), 띄어쓰기 유무 등 가능한 모든 동등 표현 생성"""
    if not text:
        return []
    s = normalize_art_input(text)
    raw_list = [s]
    ar = to_arabic_hang(s)
    ci = to_circled_hang(s)
    raw_list.extend([ar, ci])

    expanded = []
    for item in raw_list:
        expanded.append(item)
        nospace = re.sub(r"\s+", "", item)
        expanded.append(nospace)
        m = re.search(rf"(제\d+조(?:의\d+)?)(제?[{_CIRCLED_CHARS}\d]+항.*)", nospace)
        if m:
            expanded.append(f"{m.group(1)} {m.group(2)}")
        if item == ar:
            m_ho = re.sub(r"(항)(제\d+호)", r"\1 \2", nospace)
            if m_ho != nospace:
                expanded.append(m_ho)

    for item in list(expanded):
        if re.match(rf"^제([{_CIRCLED_CHARS}\d]+항)$", item):
            expanded.append(re.sub(r"^제", "", item))
        elif re.match(rf"^([{_CIRCLED_CHARS}\d]+항)$", item):
            expanded.append(f"제{item}")

    seen = set()
    result = []
    for item in expanded:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result

def get_citation_terms(target_reg: str, target_art: str):
    """관심 규정 및 조항에 대한 내부/파트너/타 규정 인용 검색어(동등 표현 포함) 생성"""
    clean_art = normalize_article_query(target_art)
    variants = get_hang_variants(clean_art)
    if not variants:
        variants = [clean_art]

    is_rule = "시행세칙" in target_reg
    partner_reg_name = target_reg.replace(" 시행세칙", "").replace("시행세칙", "").strip() if is_rule else f"{target_reg} 시행세칙"

    terms_internal = list(variants)

    terms_partner = []
    prefix_p = "세칙" if is_rule else "규정"
    for v in variants:
        terms_partner.extend([f"{prefix_p} {v}", f"{prefix_p}{v}"])

    terms_external = []
    target_nospace = re.sub(r"\s+", "", target_reg)
    for v in variants:
        terms_external.extend([
            f"「{target_reg}」 {v}",
            f"「{target_reg}」{v}",
            f"{target_reg} {v}",
            f"{target_reg}{v}",
            f"{target_nospace} {v}",
            f"{target_nospace}{v}",
        ])
    short_name = target_reg.split()[-1]
    if len(short_name) >= 3 and short_name != target_reg:
        for v in variants:
            terms_external.extend([f"{short_name} {v}", f"{short_name}{v}"])

    def _dedup(lst):
        seen = set()
        return [x for x in lst if not (x in seen or seen.add(x))]

    return clean_art, partner_reg_name, _dedup(terms_internal), _dedup(terms_partner), _dedup(terms_external)

def highlight_terms(text: str, terms: list, color: str = "red") -> str:
    """텍스트 내 일치하는 검색어들을 지정 색상 마크다운으로 하이라이트 (긴 구문 우선 · 영문 대소문자 무시 · HWP 깨진 기호 복원)"""
    if not text:
        return ""
    repaired = repair_hwp_garbled_text(text)
    if not terms:
        return repaired
    clean_terms = [repair_hwp_garbled_text(t) for t in set(terms) if t and t.strip()]
    if not clean_terms:
        return repaired
    sorted_terms = sorted(set(clean_terms), key=len, reverse=True)
    pattern = re.compile("(" + "|".join(re.escape(t) for t in sorted_terms) + ")", flags=re.IGNORECASE)
    return pattern.sub(lambda m: f":{color}[**{m.group(1).replace(']', '&#93;')}**]", repaired)

# =========================================================
# 고정밀 조항 인용·역참조·정방향 인용 분석 엔진
# =========================================================
_MARKET_PREFIXES = ("유가증권시장", "코스닥시장", "코넥스시장", "파생상품시장", "증권시장")
_NON_LAW_WORDS = {
    "방법", "기법", "수법", "용법", "화법", "어법", "요법", "문법", "법칙",
    "운영", "경영", "반영", "촬영", "조영", "시영", "공영", "민영", "전영", "후영",
    "적법", "위법", "불법", "합법", "사법", "입법", "헌법", "준법"
}

_GOVERNING_PREFIX_RE = re.compile(
    r'(?:「[^」]{2,60}」|『[^』]{2,60}』|'
    r'(?<![가-힣\d])(?:(?:이|동|당해|해당|본|종전|같은)\s*)?'
    r'(?:(?:유가증권시장|코스닥시장|코넥스시장|파생상품시장|증권시장|시장감시)\s*)?'
    r'(?:(?:청산결제|업무|상장|공시|회원|수탁계약|시장감시)\s*)?'
    r'(?:(?:규정\s*)?시행세칙|세칙|규정|규칙)(?![가-힣])|'
    r'(?<![가-힣\d])(?:(?:이|동|당해|해당|본|같은)\s*)?(?:[가-힣]{2,15}(?:법률|법|시행령)|시행령|법률|법|영)(?![가-힣]))'
)

_CHAIN_TOKEN_RE = re.compile(
    rf'^(?:[\s,·~및또는내지부터까지\(\)]|'
    rf'제\s*\d+\s*조(?:\s*의\s*\d+)?|제?\s*[{_CIRCLED_CHARS}\d]+\s*항|제?\s*\d+\s*호(?:\s*의\s*\d+)?|[가-하]\s*목|'
    rf'각\s*(?:호|항|목)|같은\s*(?:조|항|호)|동(?:조|항)|전(?:항|호))+$'
)

_RANGE_CITE_RE = re.compile(
    r'제\s*(\d+)\s*조(?:\s*의\s*(\d+))?\s*(?:부터|~|내지)\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?(?:\s*까지)?'
)

def extract_market_prefix(reg_name: str) -> str:
    """규정명에서 시장 소속 접두어('유가증권시장', '코스닥시장' 등) 추출"""
    if not reg_name:
        return ""
    for mk in _MARKET_PREFIXES:
        if reg_name.startswith(mk):
            return mk
    return ""

def parse_article_num_key(art_str: str):
    """단일 조 번호('제25조', '제20조의2')일 때만 (조, 가지조) 튜플 반환; 항/호 포함 시 None"""
    if not art_str:
        return None
    s = re.sub(r"\s+", "", art_str)
    m = re.match(r'^제(\d+)조(?:의(\d+))?$', s)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)) if m.group(2) else 0)

def build_clause_pattern(clean_art: str):
    """
    가지조항·가지호 경계를 엄격히 보호하는 조항 매칭 정규식 생성:
    - '제20조'는 '제20조', '제20조제1항', '제20조제①항'에 매칭하되 '제20조의2'는 엄격 제외
    - '제26조제1항제2호'는 '제26조제①항제2호'에 매칭하되 '제26조제1항제2호의2'는 엄격 제외
    """
    ar = to_arabic_hang(re.sub(r'\s+', '', clean_art))
    parts = re.findall(r'제\d+조(?:의\d+)?|제?\d+항|제?\d+호(?:의\d+)?|[가-하]목', ar)
    if not parts or ''.join(parts) != ar:
        return re.compile(re.escape(clean_art))

    regex_parts = []
    for p in parts:
        m_hang = re.match(r'^(제?)(\d+)항$', p)
        if m_hang:
            num = m_hang.group(2)
            c = ARABIC_TO_CIRCLED.get(num)
            num_pat = f'(?:{num}|{c})' if c else num
            regex_parts.append(rf'제?\s*{num_pat}\s*항')
        else:
            regex_parts.append(re.escape(p))

    core = r'\s*'.join(regex_parts)
    last = parts[-1]
    if last.endswith('조') or last.endswith('호'):
        core += r'(?!\s*의\s*\d+)'
    elif re.search(r'의\d+$', last):
        core += r'(?!\d)'
    return re.compile(core)

def detect_governing_prefix(content: str, start: int):
    """
    content의 start 위치에서 시작하는 조항 인용을 지배하는 법령/규정 접두어를 탐지.
    - 직전 직접 접두어 ('규정 제25조', '「유가증권시장 업무규정」 제20조의2')
    - 연속 조항 열거 상속 ('규정 제6조제2항, 제25조' -> '규정')
    - '같은 규정' / '같은 법' -> 같은 문장 내 선행 「...」/『...』로 자동 복원
    - 따옴표 정의 '(이하 "OO"라 한다)'나 비법령어('방법', '운영')는 철저히 무시
    """
    chunk = content[max(0, start - 220):start]
    before = re.split(r'[\.\n;]', chunk)[-1]
    matches = list(_GOVERNING_PREFIX_RE.finditer(before))
    for m in reversed(matches):
        p_raw = m.group(0).strip()
        last_word = p_raw.split()[-1]
        if last_word in _NON_LAW_WORDS or any(last_word.endswith(w) for w in _NON_LAW_WORDS):
            continue
        after_p = before[m.end():]
        if after_p.strip() == '' or _CHAIN_TOKEN_RE.match(after_p):
            # '같은 규정' / '같은 세칙' / '같은 법'은 같은 문장 내 직전 「...」로 복원
            if re.match(r'^같은\s*(?:규정|세칙|시행세칙|규칙|법|법률|영|시행령)$', p_raw):
                quoted_before = re.findall(r'「[^」]{2,60}」|『[^』]{2,60}』', before[:m.start()])
                if quoted_before:
                    return quoted_before[-1]
            return p_raw
    return None

def classify_citation(curr_reg: str, target_reg: str, partner_reg: str, gov_prefix: str) -> str:
    """
    추출된 지배 접두어(gov_prefix)를 바탕으로 인용 분류 반환:
    'internal' | 'partner' | 'external' | 'ignore'
    """
    is_target_rule = ("시행세칙" in target_reg or "세칙" in target_reg or "규칙" in target_reg)
    p_clean = re.sub(r'[「」『』\"\'\s]+', '', gov_prefix or '')
    target_nospace = re.sub(r'\s+', '', target_reg)
    target_short = target_reg.split()[-1]

    # 1. 내부 참조 (curr_reg == target_reg)
    if curr_reg == target_reg:
        if not gov_prefix:
            return "internal"
        if is_target_rule:
            self_set = {
                "세칙", "시행세칙", "이세칙", "이시행세칙", "동세칙", "본세칙",
                "당해세칙", "해당세칙", "종전세칙", "같은세칙", "규칙", "이규칙", target_nospace
            }
            if p_clean in self_set or (len(target_nospace) >= 4 and target_nospace in p_clean):
                return "internal"
            return "ignore"
        else:
            self_set = {
                "규정", "이규정", "동규정", "본규정", "당해규정", "해당규정",
                "종전규정", "같은규정", target_short, f"이{target_short}", target_nospace
            }
            if p_clean in self_set or p_clean == target_nospace:
                return "internal"
            return "ignore"

    # 2. 파트너 규정 참조 (규정 ↔ 시행세칙)
    elif partner_reg and curr_reg == partner_reg:
        if not gov_prefix:
            return "ignore"
        if not is_target_rule:
            # 대상: 규정, 현재: 시행세칙 -> '규정', '업무규정', '유가증권시장업무규정' 등
            if "세칙" in p_clean or "법" in p_clean or p_clean in ("영", "시행령"):
                return "ignore"
            if p_clean in {"규정", "이규정", "당해규정", "해당규정", "종전규정", target_short, target_nospace} or target_nospace in p_clean:
                return "partner"
            return "ignore"
        else:
            # 대상: 시행세칙, 현재: 규정 -> '세칙', '시행세칙', full name
            if p_clean in {"세칙", "시행세칙", "당해세칙", "해당세칙", target_nospace} or target_nospace in p_clean:
                return "partner"
            return "ignore"

    # 3. 타 규정 참조 (제3의 규정)
    else:
        if not gov_prefix:
            return "ignore"
        # 대상이 규정일 때 '유가증권시장업무규정시행세칙'은 제외
        if not is_target_rule and "세칙" in p_clean:
            return "ignore"
        # 정식 명칭(공백 무시) 포함 매칭
        if p_clean == target_nospace or (len(target_nospace) >= 4 and target_nospace in p_clean):
            return "external"
        # 동일 시장 내 약칭 매칭 (예: 유가증권시장 상장규정 내 '업무규정 제20조의2' -> 유가증권시장 업무규정)
        target_mk = extract_market_prefix(target_reg)
        curr_mk = extract_market_prefix(curr_reg)
        if not is_target_rule and target_mk and target_mk == curr_mk and len(target_short) >= 3 and p_clean == target_short:
            return "external"
        return "ignore"

_SAME_ART_PRONOUN_RE = re.compile(
    rf'(?:같은\s*조|동조)\s*(제?\s*[{_CIRCLED_CHARS}\d]+\s*항(?:\s*제?\s*\d+\s*호(?:\s*의\s*\d+)?)?(?:\s*[가-하]\s*목)?|'
    rf'제?\s*\d+\s*호(?:\s*의\s*\d+)?(?:\s*[가-하]\s*목)?)'
)
_ANY_BASE_ART_RE = re.compile(r'제\s*\d+\s*조(?:\s*의\s*\d+)?')

def find_article_citations_in_text(
    content: str,
    clean_art: str,
    curr_reg: str,
    target_reg: str,
    partner_reg: str = None,
    clause_pat=None
):
    """
    단일 조항 본문에서 target_reg의 clean_art를 인용하는 모든 유효 span을
    {'internal': [...], 'partner': [...], 'external': [...]} 및 범위인용 여부로 반환.
    - 직접·연속 열거 매칭, 조문 범위 인용('제23조 내지 제25조'), '같은 조/동조 제N항' 문맥 복원 포함.
    """
    if not content:
        return {"internal": [], "partner": [], "external": []}, False

    if partner_reg is None:
        partner_reg = (
            target_reg.replace(" 시행세칙", "").replace("시행세칙", "").strip()
            if "시행세칙" in target_reg else f"{target_reg} 시행세칙"
        )

    content = repair_hwp_garbled_text(content)
    if clause_pat is None:
        clause_pat = build_clause_pattern(clean_art)

    spans_by_cat = {"internal": [], "partner": [], "external": []}
    matched_via_range = False

    # 1. 직접 및 연속 열거 조항 매칭
    for m in clause_pat.finditer(content):
        gp = detect_governing_prefix(content, m.start())
        cat = classify_citation(curr_reg, target_reg, partner_reg, gp)
        if cat in spans_by_cat:
            spans_by_cat[cat].append(m.span())

    # 2. '같은 조 제N항' / '동조 제N항' 대명사 문맥 복원 (하위 항·호 검색 또는 조 전체 검색 모두 지원)
    if "같은" in content or "동조" in content:
        for sm in _SAME_ART_PRONOUN_RE.finditer(content):
            # 동일 문장 내 직전 명시적 '제X조(의Y)' 탐색
            sent_start = max(content.rfind(".", 0, sm.start()), content.rfind("\n", 0, sm.start()), content.rfind(";", 0, sm.start())) + 1
            prior_segment = content[sent_start:sm.start()]
            art_matches = list(_ANY_BASE_ART_RE.finditer(prior_segment))
            if art_matches:
                last_art_m = art_matches[-1]
                base_art_str = re.sub(r"\s+", "", last_art_m.group(0))
                sub_str = re.sub(r"\s+", "", sm.group(1))
                reconstructed = normalize_art_input(f"{base_art_str}{sub_str}")
                if clause_pat.match(reconstructed):
                    abs_art_start = sent_start + last_art_m.start()
                    gp = detect_governing_prefix(content, abs_art_start)
                    cat = classify_citation(curr_reg, target_reg, partner_reg, gp)
                    if cat in spans_by_cat:
                        spans_by_cat[cat].append(sm.span())

    # 3. 단일 조 번호 검색 시 조문 범위 인용('제23조부터 제27조까지', '제23조 내지 제25조') 추가 탐지
    target_key = parse_article_num_key(clean_art)
    if target_key is not None and ("부터" in content or "내지" in content or "~" in content):
        for rm in _RANGE_CITE_RE.finditer(content):
            s_key = (int(rm.group(1)), int(rm.group(2)) if rm.group(2) else 0)
            e_key = (int(rm.group(3)), int(rm.group(4)) if rm.group(4) else 0)
            if s_key <= target_key <= e_key:
                r_span = rm.span()
                gp = detect_governing_prefix(content, rm.start())
                cat = classify_citation(curr_reg, target_reg, partner_reg, gp)
                if cat in spans_by_cat:
                    already_covered = any(s <= r_span[1] and e >= r_span[0] for s, e in spans_by_cat[cat])
                    if not already_covered:
                        matched_via_range = True
                    spans_by_cat[cat].append(r_span)

    return spans_by_cat, matched_via_range

_OUTGOING_ART_RE = re.compile(
    rf'제\s*\d+\s*조(?:\s*의\s*\d+)?(?:\s*제?\s*[{_CIRCLED_CHARS}\d]+\s*항)?(?:\s*제?\s*\d+\s*호(?:\s*의\s*\d+)?)?(?:\s*[가-하]\s*목)?'
)

def extract_outgoing_citations(content: str, curr_reg: str = "", all_reg_names: list = None) -> list:
    """
    관심 조항 본문에서 인용하고 있는 타 조항/타 규정(정방향 인용)을 추출하고
    DB에 존재하는 규정명과 매칭하여 원클릭 탐색 정보를 함께 반환.
    """
    if not content:
        return []
    all_reg_names = all_reg_names or []
    is_curr_rule = ("시행세칙" in curr_reg or "세칙" in curr_reg or "규칙" in curr_reg)
    partner_reg = (
        curr_reg.replace(" 시행세칙", "").replace("시행세칙", "").strip()
        if is_curr_rule else f"{curr_reg} 시행세칙"
    )
    curr_mk = extract_market_prefix(curr_reg)
    reg_nospace_map = {re.sub(r"\s+", "", r): r for r in all_reg_names}

    def _resolve_reg(prefix: str):
        if not prefix:
            return curr_reg
        p_clean = re.sub(r'[「」『』\"\'\s]+', '', prefix)
        if p_clean in reg_nospace_map:
            return reg_nospace_map[p_clean]
        for k_ns, full_r in reg_nospace_map.items():
            if len(k_ns) >= 4 and k_ns in p_clean:
                if "세칙" not in p_clean and "세칙" in k_ns:
                    continue
                return full_r
        if is_curr_rule and p_clean in {"규정", "이규정", "당해규정", "해당규정"}:
            return partner_reg if partner_reg in all_reg_names else ""
        if not is_curr_rule and p_clean in {"세칙", "시행세칙"}:
            return partner_reg if partner_reg in all_reg_names else ""
        if p_clean in {"이규정", "본규정", "동규정", "이세칙", "본세칙", "동세칙", "이규칙"}:
            return curr_reg
        # 동일 시장 내 약칭 (예: 상장규정, 공시규정, 업무규정)
        if curr_mk:
            cand = f"{curr_mk} {p_clean}"
            if cand in all_reg_names:
                return cand
        return ""

    content = repair_hwp_garbled_text(content)
    outgoing = []
    seen = set()
    for m in _OUTGOING_ART_RE.finditer(content):
        raw_clause = m.group(0)
        norm_clause = re.sub(r"\s+", "", raw_clause)
        gp = detect_governing_prefix(content, m.start())
        prefix_label = gp if gp else "자체 내부"
        resolved_reg = _resolve_reg(gp)
        key = (prefix_label, norm_clause)
        if key not in seen:
            seen.add(key)
            outgoing.append({
                "prefix": prefix_label,
                "clause": norm_clause,
                "raw": raw_clause,
                "full_label": f"{prefix_label} {norm_clause}" if gp else norm_clause,
                "resolved_reg": resolved_reg,
                "base_art": extract_base_article(norm_clause),
            })
    return outgoing

def is_external_prefixed(content: str, start: int, is_rule: bool) -> bool:
    """하위 호환 래퍼: 내부 조항이 아닌 외부 법규/상·하위 규정에 종속된 인용인지 판별"""
    gp = detect_governing_prefix(content, start)
    if not gp:
        return False
    p_clean = re.sub(r'[「」『』\"\'\s]+', '', gp)
    if is_rule:
        return p_clean not in {"세칙", "시행세칙", "이세칙", "본세칙", "동세칙", "당해세칙", "해당세칙", "종전세칙"}
    return p_clean not in {"규정", "이규정", "본규정", "동규정", "당해규정", "해당규정", "종전규정"}

def find_valid_internal_matches(content: str, terms: list, is_rule: bool):
    """하위 호환 래퍼: 외부 접두어가 붙지 않은 순수 내부 참조 구간 반환"""
    if not content or not terms:
        return []
    sorted_terms = sorted(set(terms), key=len, reverse=True)
    pattern = re.compile("(" + "|".join(re.escape(t) for t in sorted_terms) + ")")
    valid_spans = []
    for m in pattern.finditer(content):
        start, end = m.span()
        if not is_external_prefixed(content, start, is_rule):
            valid_spans.append((start, end))
    return valid_spans

def highlight_spans(text: str, spans: list, color: str = "red") -> str:
    """주어진 인덱스 구간(spans)들만 지정 색상 마크다운으로 하이라이트 (HWP 깨진 기호 복원 포함)"""
    if not text:
        return ""
    res = repair_hwp_garbled_text(text)
    if not spans:
        return res
    sorted_spans = sorted(set(spans), key=lambda x: (x[0], -x[1]))
    merged = []
    for s, e in sorted_spans:
        if not merged:
            merged.append([s, e])
        else:
            prev = merged[-1]
            if s <= prev[1]:
                prev[1] = max(prev[1], e)
            else:
                merged.append([s, e])
    for start, end in reversed(merged):
        seg = res[start:end].replace("]", "&#93;")
        res = res[:start] + f":{color}[**{seg}**]" + res[end:]
    return res


# =========================================================
# 2. HWP -> TXT 및 TXT -> CSV 변환 관련 함수
# =========================================================
def convert_hwp_to_txt_st():
    """Streamlit 환경에서 실행하기 위한 HWP -> TXT 파싱 로직"""
    target_dir = Path(DATA_DIR)
    
    if not target_dir.is_dir():
        return -1, 0, 0, f"'{DATA_DIR}' 폴더가 없습니다."

    hwp_files = list(target_dir.glob("*.hwp"))
    if not hwp_files:
        return 0, 0, 0, f"'{DATA_DIR}' 폴더 내에 .hwp 파일이 없습니다."

    converted = 0
    skipped = 0
    errors = 0
    
    progress_bar = st.progress(0)
    status_text = st.empty()
    
    for idx, hwp_path in enumerate(hwp_files):
        txt_path = hwp_path.with_suffix(".txt")
        
        if txt_path.exists():
            skipped += 1
        else:
            status_text.text(f"처리 중: {hwp_path.name}")
            
            # 파이썬 내부 모듈(hwp5txt)을 직접 호출
            original_argv = sys.argv
            sys.argv = ['hwp5txt', '--output', str(txt_path), str(hwp_path)]
            
            try:
                hwp5.hwp5txt.main()
                # 에러 없이 정상 리턴되는 경우 카운트 증가
                converted += 1
            except SystemExit as e:
                # hwp5txt.main()이 내부적으로 sys.exit()을 호출하는 경우 에러 코드로 분기
                if e.code == 0 or e.code is None:
                    converted += 1
                else:
                    st.error(f"'{hwp_path.name}' 변환 실패 (에러 코드: {e.code})")
                    errors += 1
            except Exception as e:
                st.error(f"'{hwp_path.name}' 처리 중 알 수 없는 오류: {e}")
                errors += 1
            finally:
                sys.argv = original_argv
                
        progress_bar.progress((idx + 1) / len(hwp_files))
        
    status_text.empty()
    progress_bar.empty()
    return converted, skipped, errors, "완료"

def read_source_text(filename: str) -> str:
    path = Path(filename)
    if not path.exists():
        raise FileNotFoundError(f'"{filename}" 파일을 찾을 수 없습니다.')

    encodings_to_try = ["utf-8", "cp949", "euc-kr"]
    text = None
    for enc in encodings_to_try:
        try:
            with path.open("r", encoding=enc) as f:
                text = f.read()
            break
        except UnicodeDecodeError:
            continue

    if text is None:
        with path.open("rb") as f:
            text = f.read().decode("utf-8", errors="ignore")
    return repair_hwp_garbled_text(text)

def clean_text(s: str) -> str:
    if s is None: return ""
    s = repair_hwp_garbled_text(s).replace("\t", " ")
    return re.sub(r"\s+", " ", s).strip()

def parse_moks(base_ref: str, article_id: str, title: str, hang: str, ho: str, ho_text: str):
    rows = []
    mok_matches = list(MOK_PATTERN.finditer(ho_text))
    if not mok_matches: return rows

    for i, m in enumerate(mok_matches):
        mok_char = m.group(2)
        start = m.start(2)
        end = mok_matches[i + 1].start(2) if i + 1 < len(mok_matches) else len(ho_text)
        mok_text = ho_text[start:end].strip()
        base_ref_mok = f"{base_ref}{mok_char}목"

        rows.append({
            "참조번호": base_ref_mok, "조": article_id, "조명": title,
            "항": hang, "호": ho, "목": mok_char, "내용": mok_text
        })
    return rows

def format_ho_ref(ho_num: str) -> str:
    if "의" in ho_num:
        main, sub = ho_num.split("의", 1)
        return f"제{main}호의{sub}"
    return f"제{ho_num}호"

def parse_h_block(article_id: str, title: str, h_char: str, block_raw: str):
    rows = []
    ho_matches = list(HO_PATTERN.finditer(block_raw))

    if not ho_matches:
        content = block_raw.strip()
        rows.append({
            "참조번호": f"{article_id}제{h_char}항", "조": article_id, "조명": title,
            "항": h_char, "호": "0", "목": "0", "내용": content
        })
    else:
        hang_main = block_raw[: ho_matches[0].start(0)].strip()
        if hang_main:
            rows.append({
                "참조번호": f"{article_id}제{h_char}항", "조": article_id, "조명": title,
                "항": h_char, "호": "0", "목": "0", "내용": hang_main
            })

    for i, match in enumerate(ho_matches):
        start = match.start(2)
        end = ho_matches[i + 1].start(0) if i + 1 < len(ho_matches) else len(block_raw)
        ho_text = block_raw[start:end].strip()

        m2 = re.match(r"(\d+(?:의\d+)*)\.\s*(.*)", ho_text, flags=re.S)
        if m2:
            ho_num = m2.group(1)
            remainder = m2.group(2)
        else:
            ho_num = match.group(2)
            remainder = ho_text

        mok_matches = list(MOK_PATTERN.finditer(remainder))
        if mok_matches: ho_main = remainder[: mok_matches[0].start(0)].strip()
        else: ho_main = remainder.strip()

        base_ref = f"{article_id}제{h_char}항{format_ho_ref(ho_num)}"
        rows.append({
            "참조번호": base_ref, "조": article_id, "조명": title,
            "항": h_char, "호": ho_num, "목": "0", "내용": ho_main
        })
        rows.extend(parse_moks(base_ref, article_id, title, h_char, ho_num, remainder))
    return rows

def parse_article_with_hang(article_id: str, title: str, body_text: str):
    rows = []
    hang_matches = list(HANG_PATTERN.finditer(body_text))
    if not hang_matches:
        return parse_article_no_hang(article_id, title, body_text)
    lead = body_text[:hang_matches[0].start(0)].strip()
    if lead:
        rows.extend(parse_article_no_hang(article_id, title, lead))
    for i, hm in enumerate(hang_matches):
        h_char = hm.group(2)
        start = hm.start(2)
        end = hang_matches[i + 1].start(2) if i + 1 < len(hang_matches) else len(body_text)
        block_raw = body_text[start:end].strip()
        rows.extend(parse_h_block(article_id, title, h_char, block_raw))
    return rows

def parse_article_no_hang(article_id: str, title: str, body_text: str):
    rows = []
    ho_matches = list(HO_PATTERN.finditer(body_text))

    if not ho_matches:
        content = body_text.strip()
        rows.append({
            "참조번호": article_id, "조": article_id, "조명": title,
            "항": "0", "호": "0", "목": "0", "내용": content
        })
        return rows

    base_text = body_text[: ho_matches[0].start(0)].strip()
    if base_text:
        rows.append({
            "참조번호": article_id, "조": article_id, "조명": title,
            "항": "0", "호": "0", "목": "0", "내용": base_text
        })

    for i, match in enumerate(ho_matches):
        start = match.start(2)
        end = ho_matches[i + 1].start(0) if i + 1 < len(ho_matches) else len(body_text)
        ho_text = body_text[start:end].strip()

        m2 = re.match(r"(\d+(?:의\d+)*)\.\s*(.*)", ho_text, flags=re.S)
        if m2:
            ho_num = m2.group(1)
            remainder = m2.group(2)
        else:
            ho_num = match.group(2)
            remainder = ho_text

        mok_matches = list(MOK_PATTERN.finditer(remainder))
        if mok_matches: ho_main = remainder[: mok_matches[0].start(0)].strip()
        else: ho_main = remainder.strip()

        base_ref = f"{article_id}{format_ho_ref(ho_num)}"
        rows.append({
            "참조번호": base_ref, "조": article_id, "조명": title,
            "항": "0", "호": ho_num, "목": "0", "내용": ho_main
        })
        rows.extend(parse_moks(base_ref, article_id, title, "0", ho_num, remainder))
    return rows

def parse_article(article_text: str):
    rows = []
    lines_local = article_text.splitlines()
    if not lines_local: return rows

    header_line = lines_local[0]
    m = ARTICLE_ID_PATTERN.match(header_line)
    if not m: return rows
    article_id = m.group(1)

    after = header_line[m.end() :]
    after_strip = after.lstrip()

    if after_strip.startswith("삭제"):
        rows.append({
            "참조번호": article_id, "조": article_id, "조명": "삭제",
            "항": "0", "호": "0", "목": "0", "내용": article_text.strip()
        })
        return rows

    # 조항명(제목)은 article_id 직후 공백 뒤 바로 '('로 시작하는 경우에만 인식하며 중첩 괄호 지원
    title = ""
    first_body_part = after
    if after_strip.startswith("("):
        depth = 0
        close_idx = -1
        for pos, ch in enumerate(after_strip):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close_idx = pos
                    break
        if close_idx != -1:
            title = after_strip[1:close_idx].strip()
            first_body_part = after_strip[close_idx + 1:]

    body_lines_local = []
    if first_body_part is not None: body_lines_local.append(first_body_part.strip())
    if len(lines_local) > 1: body_lines_local.extend(lines_local[1:])
    body_text = "\n".join(body_lines_local).strip()

    if not body_text:
        rows.append({
            "참조번호": article_id, "조": article_id, "조명": title,
            "항": "0", "호": "0", "목": "0", "내용": ""
        })
        return rows

    if HANG_PATTERN.search(body_text):
        rows.extend(parse_article_with_hang(article_id, title, body_text))
    else:
        rows.extend(parse_article_no_hang(article_id, title, body_text))
    return rows

def parse_all(text: str):
    text = repair_hwp_garbled_text(text)
    lines = text.splitlines()
    current_chapter_no = ""
    current_chapter_title = ""
    current_section_no = ""
    current_section_title = ""
    article_meta = []

    for idx, line in enumerate(lines):
        s = line.strip()
        m_ch = CHAPTER_PATTERN.match(s)
        if m_ch:
            current_chapter_no = m_ch.group(1)
            current_chapter_title = m_ch.group(2).strip()
            continue
        m_se = SECTION_PATTERN.match(s)
        if m_se:
            current_section_no = m_se.group(1)
            current_section_title = m_se.group(2).strip()
            continue
        if re.match(r"^부칙\b", s):
            current_chapter_no = "부칙"
            current_chapter_title = s
            current_section_no = ""
            current_section_title = ""
            continue
        if re.match(r"^제\d+조", s):
            article_meta.append((idx, current_chapter_no, current_chapter_title, current_section_no, current_section_title))

    article_texts = []
    for i, meta in enumerate(article_meta):
        start = meta[0]
        end = article_meta[i + 1][0] if i + 1 < len(article_meta) else len(lines)
        seg_lines = []
        for j in range(start, end):
            line = lines[j]
            t = line.strip()
            if (
                t == ""
                or t == "조항 인쇄"
                or CHAPTER_PATTERN.match(t)
                or SECTION_PATTERN.match(t)
                or re.match(r"^부칙\s*(?:<|\(|$)", t)
            ):
                continue
            seg_lines.append(line)
        article_texts.append((meta, "\n".join(seg_lines)))

    all_rows = []
    for meta, art_text in article_texts:
        _, ch_no, ch_title, se_no, se_title = meta
        rows = parse_article(art_text)
        for r in rows:
            r["장번호"] = ch_no
            r["장명"] = ch_title
            r["절번호"] = se_no
            r["절명"] = se_title
        all_rows.extend(r for r in rows)

    rows_clean = []
    for r in all_rows:
        hang = str(r.get("항", "0"))
        ho = str(r.get("호", "0"))
        mok = str(r.get("목", "0"))

        if mok != "0": level = "목"
        elif ho != "0": level = "호"
        elif hang != "0": level = "항"
        else: level = "조"

        rows_clean.append({
            "구분": level,
            "장번호": clean_text(r.get("장번호", "")),
            "장명": clean_text(r.get("장명", "")),
            "절번호": clean_text(r.get("절번호", "")),
            "절명": clean_text(r.get("절명", "")),
            "참조번호": clean_text(r.get("참조번호", "")),
            "조명": clean_text(r.get("조명", "")),
            "조": clean_text(r.get("조", "")),
            "항": hang, "호": ho, "목": mok,
            "내용": clean_text(r.get("내용", "")),
        })

    return pd.DataFrame(rows_clean, columns=["구분", "장번호", "장명", "절번호", "절명", "참조번호", "조명", "조", "항", "호", "목", "내용"])

def convert_txt_files_to_csv():
    """Streamlit 환경에서 실행하기 위한 파싱 로직 래핑 함수"""
    target_dir = Path(DATA_DIR)
    
    if not target_dir.is_dir():
        return -1, 0, 0, f"'{DATA_DIR}' 폴더가 없습니다."

    txt_files = list(target_dir.glob("*.txt"))
    if not txt_files:
        return 0, 0, 0, f"'{DATA_DIR}' 폴더 내에 .txt 파일이 없습니다."

    converted = 0
    skipped = 0
    errors = 0
    
    progress_bar = st.progress(0)
    status_text = st.empty()
    
    for idx, txt_path in enumerate(txt_files):
        output_csv_path = txt_path.with_suffix(".csv")
        
        if output_csv_path.exists():
            skipped += 1
        else:
            try:
                status_text.text(f"처리 중: {txt_path.name}")
                text = read_source_text(str(txt_path))
                df = parse_all(text)
                df.to_csv(output_csv_path, index=False, encoding="utf-8-sig")
                converted += 1
            except Exception as e:
                st.error(f"'{txt_path.name}' 처리 중 오류: {e}")
                errors += 1
        
        progress_bar.progress((idx + 1) / len(txt_files))
        
    status_text.empty()
    progress_bar.empty()
    return converted, skipped, errors, "완료"


# =========================================================
# 3. DB 핸들링 및 최적화 함수
# =========================================================

# 전역 DB 연결 상태 진단 객체
DB_DIAGNOSTICS = {
    "supabase_configured": False,
    "supabase_connected": False,
    "connected_url": None,
    "connected_host": None,
    "project_ref": None,
    "error_message": None,
    "candidate_results": []
}

def mask_db_url(url: str) -> str:
    """보안을 위해 URL 내 비밀번호 마스킹"""
    if not url:
        return ""
    return re.sub(r":([^@]+)@", r":****@", url)

def extract_host_from_url(url: str) -> str:
    """URL에서 호스트 및 포트 추출"""
    if not url:
        return ""
    m = re.search(r"@([^/]+)", url)
    return m.group(1) if m else "Supabase Cloud"

def normalize_pg_url(url: str) -> str:
    """PostgreSQL URL 내 비밀번호의 특수문자(%21, %40 등) 안전 인코딩 및 정규화"""
    if not url or not url.startswith("postgresql://"):
        return url
    prefix = "postgresql://"
    rest = url[len(prefix):]
    if "@" not in rest:
        return url
    last_at = rest.rfind("@")
    userinfo = rest[:last_at]
    hostinfo = rest[last_at + 1:]
    
    if ":" in userinfo:
        user, pwd = userinfo.split(":", 1)
        decoded_pwd = urllib.parse.unquote(pwd)
        encoded_pwd = urllib.parse.quote(decoded_pwd, safe="")
        return f"{prefix}{user}:{encoded_pwd}@{hostinfo}"
    return url

def get_candidate_db_urls(raw_url: str) -> list:
    """다양한 연결 형태(세션 풀러, 직접 연결, 트랜잭션 풀러 등)의 후보 URL 목록 생성"""
    if not raw_url or not raw_url.startswith("postgresql://"):
        return [raw_url] if raw_url else []
    
    prefix = "postgresql://"
    rest = raw_url[len(prefix):]
    if "@" not in rest:
        return [raw_url]
    
    last_at = rest.rfind("@")
    userinfo = rest[:last_at]
    host_db = rest[last_at + 1:]
    
    if "/" not in host_db:
        return [raw_url]
    
    host_port, dbname = host_db.split("/", 1)
    if ":" in host_port:
        host, port = host_port.split(":", 1)
    else:
        host, port = host_port, "5432"
        
    if ":" in userinfo:
        user, pwd = userinfo.split(":", 1)
        encoded_pwd = urllib.parse.quote(urllib.parse.unquote(pwd), safe="")
    else:
        user = userinfo
        encoded_pwd = ""
        
    pwd_part = f":{encoded_pwd}" if encoded_pwd else ""
    
    # Supabase 프로젝트 Ref 식별
    project_ref = None
    if "." in user:
        project_ref = user.split(".", 1)[1]
    elif "supabase.co" in host:
        m = re.search(r"(?:db\.)?([a-z0-9]+)\.supabase\.co", host)
        if m:
            project_ref = m.group(1)
            
    candidates = []
    # 1. 정규화된 원본 URL (최우선 시도)
    candidates.append(f"{prefix}{user}{pwd_part}@{host_port}/{dbname}")
    
    # 2. Supabase 프로젝트인 경우 연결 후보 다각화
    if project_ref:
        # 후보 A: 도쿄 세션 풀러 (Session mode, IPv4 지원, 포트 5432)
        candidates.append(f"{prefix}postgres.{project_ref}{pwd_part}@aws-0-ap-northeast-1.pooler.supabase.com:5432/{dbname}")
        # 후보 B: 도쿄 트랜잭션 풀러 (Transaction mode, IPv4 지원, 포트 6543)
        candidates.append(f"{prefix}postgres.{project_ref}{pwd_part}@aws-0-ap-northeast-1.pooler.supabase.com:6543/{dbname}")
        # 후보 C: 직접 연결 (Direct connection, 포트 5432)
        candidates.append(f"{prefix}postgres{pwd_part}@db.{project_ref}.supabase.co:5432/{dbname}")
        # 후보 D: 서울 세션 풀러 (서울 리전 풀러 포트 5432)
        candidates.append(f"{prefix}postgres.{project_ref}{pwd_part}@aws-0-ap-northeast-2.pooler.supabase.com:5432/{dbname}")
        
    # 중복 제거 (순서 보존)
    seen = set()
    result = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            result.append(c)
    return result

def get_db_url():
    """Supabase PostgreSQL 연결 URL 확인 (Streamlit secrets -> 환경 변수 -> secrets.toml)"""
    # 1. Streamlit secrets 확인 (다양한 설정 키 및 섹션 지원)
    try:
        for key in ["SUPABASE_DB_URL", "DATABASE_URL", "POSTGRES_URL"]:
            if key in st.secrets and st.secrets[key]:
                return str(st.secrets[key]).strip()
        if "database" in st.secrets and "url" in st.secrets["database"] and st.secrets["database"]["url"]:
            return str(st.secrets["database"]["url"]).strip()
        if "connections" in st.secrets:
            conns = st.secrets["connections"]
            if "supabase" in conns and "url" in conns["supabase"] and conns["supabase"]["url"]:
                return str(conns["supabase"]["url"]).strip()
            if "postgresql" in conns and "url" in conns["postgresql"] and conns["postgresql"]["url"]:
                return str(conns["postgresql"]["url"]).strip()
    except Exception:
        pass
        
    # 2. OS 환경 변수 확인
    for env_key in ["SUPABASE_DB_URL", "DATABASE_URL", "POSTGRES_URL"]:
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val
        
    # 3. 로컬 .streamlit/secrets.toml 직접 탐색
    secrets_path = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
    if secrets_path.exists():
        try:
            try:
                import tomllib
                with open(secrets_path, "rb") as f:
                    s_data = tomllib.load(f)
            except ImportError:
                import toml
                s_data = toml.load(str(secrets_path))
            for key in ["SUPABASE_DB_URL", "DATABASE_URL", "POSTGRES_URL"]:
                if key in s_data and s_data[key]:
                    return str(s_data[key]).strip()
            if "database" in s_data and "url" in s_data["database"] and s_data["database"]["url"]:
                return str(s_data["database"]["url"]).strip()
        except Exception:
            pass
            
    return ""

def to_sqlalchemy_url(url: str) -> str:
    """SQLAlchemy dialect driver 지정 (psycopg2 우선, 없으면 psycopg3)"""
    if not url:
        return url
    if url.startswith("postgresql://"):
        try:
            import psycopg2
            return url.replace("postgresql://", "postgresql+psycopg2://", 1)
        except ImportError:
            try:
                import psycopg
                return url.replace("postgresql://", "postgresql+psycopg://", 1)
            except ImportError:
                return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url

@st.cache_resource(show_spinner=False)
def _connect_postgres_cached(candidate_url: str):
    """지정된 URL로 커넥션 풀을 생성하고 실제 핑(ping) 테스트를 거쳐 캐싱"""
    from sqlalchemy import create_engine, text
    sa_url = to_sqlalchemy_url(candidate_url)
    engine = create_engine(
        sa_url,
        pool_size=5,
        max_overflow=10,
        pool_timeout=8,
        pool_recycle=1800,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5}
    )
    with engine.connect() as conn:
        conn.execute(text("SELECT 1;"))
    return engine

@st.cache_resource(show_spinner=False)
def _resolve_db_engine_cached(primary_url: str):
    """Supabase 연결 후보들을 1회만 검증하여 (engine, diagnostics) 반환 (실패 시 반복 타임아웃 방지)"""
    diag = {
        "supabase_configured": False,
        "supabase_connected": False,
        "connected_url": None,
        "connected_host": None,
        "project_ref": None,
        "error_message": None,
        "candidate_results": []
    }
    if not primary_url:
        diag["error_message"] = "SUPABASE_DB_URL이 설정되지 않았습니다."
        return None, diag

    diag["supabase_configured"] = True
    ref_match = re.search(r"postgres(?:\.([a-z0-9]+))?:[^@]+@(?:db\.([a-z0-9]+)\.supabase\.co|[a-z0-9.-]+)", primary_url)
    if ref_match:
        diag["project_ref"] = ref_match.group(1) or ref_match.group(2)

    candidates = get_candidate_db_urls(primary_url)
    last_error = None
    results = []

    for cand_url in candidates:
        masked = mask_db_url(cand_url)
        try:
            engine = _connect_postgres_cached(cand_url)
            diag["supabase_connected"] = True
            diag["connected_url"] = cand_url
            diag["connected_host"] = extract_host_from_url(cand_url)
            diag["error_message"] = None
            return engine, diag
        except Exception as e:
            err_str = str(e).strip()
            first_err_line = err_str.split("\n")[0]
            if "could not translate host name" in err_str:
                err_summary = "DNS 조회 실패 (호스트 주소를 찾을 수 없음)"
            elif "tenant/user" in err_str and "not found" in err_str:
                err_summary = f"프로젝트(Tenant) 미발견 ({diag['project_ref']}) — 일시정지(Paused) 상태 가능성 높음"
            elif "password authentication failed" in err_str:
                err_summary = "DB 비밀번호 인증 실패"
            elif "Connection refused" in err_str:
                err_summary = "DB 포트 접속 거부 (서버 다운 또는 방화벽)"
            elif "timeout" in err_str.lower():
                err_summary = "접속 시간 초과 (5초 Timeout)"
            else:
                err_summary = first_err_line[:120]

            results.append((masked, err_summary))
            last_error = err_summary

    diag["supabase_connected"] = False
    diag["candidate_results"] = results
    diag["error_message"] = last_error or "연결 실패"
    return None, diag

def get_db_engine():
    """캐싱된 Supabase PostgreSQL 엔진 반환 (연결 가능 시 무조건 Supabase 우선)"""
    primary_url = get_db_url()
    engine, diag = _resolve_db_engine_cached(primary_url)
    DB_DIAGNOSTICS.update(diag)
    return engine

def is_postgres():
    return get_db_engine() is not None

def sql_ph(query: str) -> str:
    """PostgreSQL에서는 %s, SQLite에서는 ? 로 플레이스홀더 변환"""
    if is_postgres():
        return query.replace("?", "%s")
    return query

def get_connection():
    """커넥션 풀에서 DB 연결 대여 (PostgreSQL) 또는 로컬 SQLite 연결 반환"""
    engine = get_db_engine()
    if engine is not None:
        try:
            return engine.raw_connection()
        except Exception:
            pass
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn

def clear_db_cache():
    """DB 데이터 변경(업로드/삭제/동기화) 시 Streamlit 읽기 캐시 전체 무효화"""
    st.cache_data.clear()

def get_sqlite_file_size() -> float:
    """로컬 SQLite DB 파일 크기(MB) 반환"""
    if not os.path.exists(DB_FILE):
        return 0.0
    try:
        return round(os.path.getsize(DB_FILE) / (1024 * 1024), 2)
    except Exception:
        return 0.0

def optimize_sqlite_db() -> dict:
    """로컬 SQLite DB의 VACUUM 및 ANALYZE를 실행하여 빈 공간 회수 및 쿼리 최적화"""
    if not os.path.exists(DB_FILE):
        return {"status": "error", "message": f"로컬 DB 파일({DB_FILE})이 존재하지 않습니다."}
    before_mb = get_sqlite_file_size()
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("VACUUM;")
        conn.execute("ANALYZE;")
        conn.commit()
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()
    after_mb = get_sqlite_file_size()
    return {
        "status": "success",
        "before_mb": before_mb,
        "after_mb": after_mb,
        "saved_mb": round(max(0.0, before_mb - after_mb), 2),
    }

def _insert_history_batch(cursor, batch_data):
    """PostgreSQL(psycopg2 / psycopg v3) 및 SQLite 양쪽의 배치 삽입 완전 호환 함수"""
    if not batch_data:
        return
    if is_postgres():
        cursor_mod = type(cursor).__module__ or ""
        if "psycopg2" in cursor_mod:
            from psycopg2.extras import execute_values
            query = '''
                INSERT INTO regulation_history 
                (regulation_name, reg_date, unique_key, ref_no, article_title, content) 
                VALUES %s
                ON CONFLICT (regulation_name, reg_date, unique_key) DO UPDATE
                SET ref_no = EXCLUDED.ref_no, article_title = EXCLUDED.article_title, content = EXCLUDED.content
            '''
            execute_values(cursor, query, batch_data, page_size=min(len(batch_data), 1000))
        else:
            cursor.executemany('''
                INSERT INTO regulation_history 
                (regulation_name, reg_date, unique_key, ref_no, article_title, content) 
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (regulation_name, reg_date, unique_key) DO UPDATE
                SET ref_no = EXCLUDED.ref_no, article_title = EXCLUDED.article_title, content = EXCLUDED.content
            ''', batch_data)
    else:
        cursor.executemany('''
            INSERT INTO regulation_history 
            (regulation_name, reg_date, unique_key, ref_no, article_title, content) 
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (regulation_name, reg_date, unique_key) DO UPDATE
            SET ref_no = excluded.ref_no, article_title = excluded.article_title, content = excluded.content
        ''', batch_data)

def normalize_regulation_name(name: str) -> str:
    """규정명 정규화:
    - Mac(NFD)과 Windows(NFC) 유니코드 정규화
    - '_전문', ' 전문', '_전문_' 등 전문 식별 태그 제거
    - '개정문', '일부개정' 등 부가 태그 제거
    - 앞뒤 언더스코어 및 공백 정리
    """
    if not name:
        return ""
    name = unicodedata.normalize('NFC', name)
    # 단어 내부의 '전문' (예: '전문직원 관리규정')을 훼손하지 않고
    # 구분자(_ 또는 공백)로 둘러싸이거나 접미사로 붙은 '전문' 태그 제거
    s = re.sub(r'[_ ]*전문(?=(_|\s|$))', '', name)
    s = re.sub(r'[_ ]*(개정문|일부개정)(?=(_|\s|$))', '', s)
    return unicodedata.normalize('NFC', s.strip(' _'))

def clean_legacy_regulation_names(conn=None):
    """DB 내 기존에 존재하는 '_전문' 등 불필요한 접미사가 붙은 규정명을 정리하고 중복 시 병합"""
    should_close = False
    if conn is None:
        conn = get_connection()
        should_close = True
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT DISTINCT regulation_name FROM regulation_history")
        names = [r[0] for r in cursor.fetchall()]
        for old_name in names:
            new_name = normalize_regulation_name(old_name)
            if new_name != old_name:
                # 동일 (new_name, reg_date, unique_key) 충돌 방지용 중복 정리 후 업데이트
                if is_postgres():
                    cursor.execute("""
                        DELETE FROM regulation_history target
                        USING regulation_history src
                        WHERE src.regulation_name = %s
                          AND target.regulation_name = %s
                          AND target.reg_date = src.reg_date
                          AND target.unique_key = src.unique_key;
                    """, (old_name, new_name))
                    cursor.execute("""
                        UPDATE regulation_history
                        SET regulation_name = %s
                        WHERE regulation_name = %s;
                    """, (new_name, old_name))
                else:
                    cursor.execute("""
                        DELETE FROM regulation_history
                        WHERE regulation_name = ?
                          AND reg_date || '_' || unique_key IN (
                              SELECT reg_date || '_' || unique_key FROM regulation_history WHERE regulation_name = ?
                          );
                    """, (new_name, old_name))
                    cursor.execute("""
                        UPDATE regulation_history
                        SET regulation_name = ?
                        WHERE regulation_name = ?;
                    """, (new_name, old_name))
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        if should_close:
            conn.close()

def init_db():
    conn = get_connection()
    conn_is_pg = not isinstance(conn, sqlite3.Connection)
    try:
        cursor = conn.cursor()
        required_tables = {"regulation_history", "regulation_uploads"}
        if HAS_KRX_CRAWLER:
            required_tables.update({
                "krx_regulation_catalog",
                "krx_revision_metadata",
                "krx_regulation_tables",
                "krx_official_links",
            })

        schema_ready = False
        try:
            if conn_is_pg:
                cursor.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema='public' AND table_type='BASE TABLE' "
                    "UNION ALL "
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname='public' AND indexname='idx_reg_content_trgm';"
                )
                present = {r[0] for r in cursor.fetchall()}
                schema_ready = required_tables.issubset(present) and "idx_reg_content_trgm" in present
            else:
                cursor.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' OR (type='index' AND name='idx_name_date');"
                )
                present = {r[0] for r in cursor.fetchall()}
                schema_ready = required_tables.issubset(present) and "idx_name_date" in present
        except Exception:
            if conn_is_pg:
                conn.rollback()
            schema_ready = False

        if not schema_ready:
            if conn_is_pg:
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS regulation_history (
                        id BIGSERIAL PRIMARY KEY,
                        regulation_name TEXT NOT NULL,
                        reg_date VARCHAR(8) NOT NULL,
                        unique_key TEXT NOT NULL,
                        ref_no TEXT,
                        article_title TEXT,
                        content TEXT,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        CONSTRAINT uq_reg_date_key UNIQUE(regulation_name, reg_date, unique_key)
                    )
                ''')
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS regulation_uploads (
                        id BIGSERIAL PRIMARY KEY,
                        filename TEXT NOT NULL,
                        regulation_name TEXT NOT NULL,
                        reg_date VARCHAR(8) NOT NULL,
                        clause_count INTEGER DEFAULT 0,
                        file_size INTEGER DEFAULT 0,
                        uploaded_at TIMESTAMPTZ DEFAULT NOW()
                    )
                ''')
                cursor.execute("ALTER TABLE regulation_history ENABLE ROW LEVEL SECURITY;")
                cursor.execute("ALTER TABLE regulation_uploads ENABLE ROW LEVEL SECURITY;")
            else:
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS regulation_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        regulation_name TEXT,
                        reg_date TEXT,
                        unique_key TEXT,
                        ref_no TEXT,
                        article_title TEXT,
                        content TEXT,
                        UNIQUE(regulation_name, reg_date, unique_key)
                    )
                ''')
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS regulation_uploads (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        filename TEXT,
                        regulation_name TEXT,
                        reg_date TEXT,
                        clause_count INTEGER DEFAULT 0,
                        file_size INTEGER DEFAULT 0,
                        uploaded_at TEXT DEFAULT (datetime('now', 'localtime'))
                    )
                ''')

            indexes = [
                "CREATE INDEX IF NOT EXISTS idx_reg_name ON regulation_history(regulation_name);",
                "CREATE INDEX IF NOT EXISTS idx_reg_date ON regulation_history(reg_date);",
                "CREATE INDEX IF NOT EXISTS idx_ref_no ON regulation_history(ref_no);",
                "CREATE INDEX IF NOT EXISTS idx_name_date ON regulation_history(regulation_name, reg_date);",
                "CREATE INDEX IF NOT EXISTS idx_uploads_name ON regulation_uploads(regulation_name);"
            ]
            if conn_is_pg:
                try:
                    cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
                    indexes.extend([
                        "CREATE INDEX IF NOT EXISTS idx_reg_content_trgm ON regulation_history USING gin (content gin_trgm_ops);",
                        "CREATE INDEX IF NOT EXISTS idx_reg_title_trgm ON regulation_history USING gin (article_title gin_trgm_ops);",
                        "CREATE INDEX IF NOT EXISTS idx_reg_ref_no_trgm ON regulation_history USING gin (ref_no gin_trgm_ops);"
                    ])
                except Exception:
                    conn.rollback()
            for idx_sql in indexes:
                cursor.execute(idx_sql)
            if HAS_KRX_CRAWLER:
                try:
                    ensure_krx_metadata_tables(conn, conn_is_pg)
                except Exception:
                    pass
            conn.commit()

        clean_legacy_regulation_names(conn)
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_db_stats():
    """실시간 DB 통계 조회 (총 규정 수, 총 레코드 수) - get_menu1_summary 캐시 재사용"""
    try:
        df = get_menu1_summary()
        if df is not None and not df.empty:
            return {
                "reg_count": int(len(df)),
                "row_count": int(df["총 조항(레코드) 수"].sum()),
            }
        return {"reg_count": 0, "row_count": 0}
    except Exception:
        return {"reg_count": 0, "row_count": 0}

@st.cache_data(ttl=600)
def get_regulation_names():
    """DB 실데이터 기준 고유 규정명 목록 조회 - get_menu1_summary 캐시 재사용"""
    try:
        df = get_menu1_summary()
        if df is not None and not df.empty:
            return df["규정명"].tolist()
        return []
    except Exception:
        return []

@st.cache_data(ttl=600)
def get_regulation_dates(reg_name):
    """DB 실데이터 기준 특정 규정의 개정일자 목록 조회 - 캐시 적용"""
    conn = get_connection()
    try:
        q = sql_ph("SELECT DISTINCT reg_date FROM regulation_history WHERE regulation_name=? ORDER BY reg_date DESC")
        dates = pd.read_sql(q, conn, params=(reg_name,))
        return dates['reg_date'].tolist()
    except Exception:
        return []
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_clause_count(reg_name, reg_date):
    """특정 규정/개정일자의 등록 조항 수 조회 - 캐시 적용"""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(sql_ph("SELECT COUNT(*) FROM regulation_history WHERE regulation_name=? AND reg_date=?"), (reg_name, reg_date))
        r = cur.fetchone()
        return r[0] if r else 0
    except Exception:
        return 0
    finally:
        conn.close()


@st.cache_data(ttl=1800)
def get_krx_catalog_live(public_only: bool = True) -> list:
    """rule.krx.co.kr 공개 규정 카탈로그 실시간 조회 (30분 캐시)."""
    if not HAS_KRX_CRAWLER:
        return []
    client = KRXRuleClient(delay_sec=0.08)
    return [c.to_dict() for c in client.fetch_catalog(public_only=public_only)]


@st.cache_data(ttl=600)
def get_krx_tables_for_revision(reg_name: str, reg_date: str) -> pd.DataFrame:
    """rule.krx.co.kr 직접 파싱으로 보존된 구조화 HTML 표 조회."""
    conn = get_connection()
    try:
        q = sql_ph(
            "SELECT ref_no, is_addendum, table_index, markdown "
            "FROM krx_regulation_tables "
            "WHERE regulation_name=? AND reg_date=? "
            "ORDER BY is_addendum, table_index"
        )
        return pd.read_sql(q, conn, params=(reg_name, reg_date))
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


@st.cache_data(ttl=600)
def get_krx_meta_counts_for_reg(reg_name: str) -> dict:
    """특정 규정의 DB 적재 연혁 수 vs krx_revision_metadata 발견 연혁 수 요약."""
    conn = get_connection()
    res = {"db_dates": 0, "krx_discovered": 0, "krx_synced": 0, "krx_tables": 0, "krx_links": 0}
    try:
        cur = conn.cursor()
        cur.execute(sql_ph("SELECT COUNT(DISTINCT reg_date) FROM regulation_history WHERE regulation_name=?"), (reg_name,))
        row = cur.fetchone()
        res["db_dates"] = int(row[0] or 0) if row else 0

        cur.execute(
            sql_ph(
                "SELECT COUNT(*), SUM(CASE WHEN is_synced=1 THEN 1 ELSE 0 END) "
                "FROM krx_revision_metadata WHERE regulation_name=? AND is_canonical_for_date=1 AND effective_date != ''"
            ),
            (reg_name,),
        )
        row2 = cur.fetchone()
        if row2:
            res["krx_discovered"] = int(row2[0] or 0)
            res["krx_synced"] = int(row2[1] or 0)

        cur.execute(sql_ph("SELECT COUNT(*) FROM krx_regulation_tables WHERE regulation_name=?"), (reg_name,))
        row3 = cur.fetchone()
        res["krx_tables"] = int(row3[0] or 0) if row3 else 0

        cur.execute(sql_ph("SELECT COUNT(*) FROM krx_official_links WHERE regulation_name=?"), (reg_name,))
        row4 = cur.fetchone()
        res["krx_links"] = int(row4[0] or 0) if row4 else 0
    except Exception:
        pass
    finally:
        conn.close()
    return res


def _render_krx_history_sync_panel(target_reg: str, key_prefix: str):
    """메뉴 2·4에서 선택한 규정의 과거 전체 연혁(2005~현재)을 rule.krx.co.kr에서 원클릭 동기화하는 패널."""
    if not HAS_KRX_CRAWLER or not target_reg:
        return

    meta_info = get_krx_meta_counts_for_reg(target_reg)
    badge = (
        f" (현재 DB {meta_info['db_dates']}개 / 포털 확인 {meta_info['krx_discovered']}개)"
        if meta_info["krx_discovered"] > 0
        else f" (현재 DB {meta_info['db_dates']}개)"
    )
    with st.expander(f"🌐 rule.krx.co.kr 과거 연혁 직접 가져오기{badge}", expanded=False):
        st.caption(
            "한국거래소 법무포털(`rule.krx.co.kr`) HTML 원문을 직접 파싱하여 **2005년 제정본부터 최신 개정본까지 과거 연혁 전체**를 "
            "기존 검색 DB에 바로 추가합니다. (이미 적재된 일자는 자동 건너뜀 · 한국 IP 로컬 `./run.sh` 실행 전용)"
        )
        hc1, hc2, hc3 = st.columns([1.4, 1.4, 1.2], vertical_alignment="bottom")
        with hc1:
            hist_opt = st.selectbox(
                "수집 범위",
                ["전체 과거 연혁 (2005~현재)", "최근 20개 연혁", "최근 10개 연혁", "최신 1개만"],
                key=f"{key_prefix}_krx_hist_opt",
            )
        with hc2:
            upgrade_opt = st.checkbox(
                "기존 HWP 일자도 HTML·표 파싱본으로 업그레이드",
                value=False,
                key=f"{key_prefix}_krx_upgrade",
            )
        with hc3:
            run_krx_btn = st.button(
                "📥 포털 연혁 동기화",
                type="primary",
                width="stretch",
                key=f"{key_prefix}_krx_run",
            )

        if run_krx_btn:
            mode = "latest" if hist_opt == "최신 1개만" else "all"
            max_rev = 20 if hist_opt == "최근 20개 연혁" else (10 if hist_opt == "최근 10개 연혁" else None)
            prog_bar = st.progress(0.0)
            status_box = st.empty()

            def _ui_cb(ev: dict):
                status_box.caption(f"⏳ {ev.get('message', '')}")
                if ev.get("phase") == "sync_revision" and ev.get("rev_total"):
                    prog_bar.progress(min(1.0, ev["rev_idx"] / max(1, ev["rev_total"])))

            try:
                res = sync_single_regulation_history(
                    target_reg,
                    conn_factory=get_connection,
                    is_pg=is_postgres(),
                    history_mode=mode,
                    max_revisions=max_rev,
                    upgrade_existing=upgrade_opt,
                    progress_cb=_ui_cb,
                )
                prog_bar.empty()
                status_box.empty()
                clear_db_cache()
                ins_n = res["pg_inserted"] if is_postgres() else res["sqlite_inserted"]
                upd_n = res["pg_updated"] if is_postgres() else res["sqlite_updated"]
                skp_n = res["pg_skipped"] if is_postgres() else res["sqlite_skipped"]
                rows_n = res["pg_rows"] if is_postgres() else res["sqlite_rows"]
                msg = (
                    f"✅ **{target_reg}** 동기화 완료 ({res['elapsed_sec']}초): "
                    f"포털 전체 {res['revisions_discovered']}개 연혁 중 신규 **{ins_n}건** · 갱신 **{upd_n}건** · "
                    f"건너뜀 {skp_n}건 (적재 조항 {rows_n:,}건, HTML 표 {res['tables_extracted']}개)"
                )
                if res.get("pg_quota_stopped"):
                    st.warning(f"{msg} — ⚠️ Supabase 안전 용량 상한({res['pg_size_mb']} MB)에 도달해 일부 중단되었습니다.")
                else:
                    st.success(msg)
                if res.get("errors"):
                    st.warning(f"일부 오류 {len(res['errors'])}건: {res['errors'][0]}")
                if ins_n > 0 or upd_n > 0:
                    st.rerun()
            except Exception as exc:
                prog_bar.empty()
                status_box.empty()
                st.error(f"❌ rule.krx.co.kr 동기화 실패: {exc}")

def parse_filename_info(filename):
    base_name = os.path.basename(filename)
    name_without_ext = os.path.splitext(base_name)[0]
    
    # Mac(NFD)과 Windows(NFC)의 한글 인코딩 차이를 NFC(결합형)로 통일
    name_without_ext = unicodedata.normalize('NFC', name_without_ext)
    
    date_match = re.search(r'(\d{8})', name_without_ext)
    reg_date = date_match.group(1) if date_match else None
    
    s = name_without_ext
    if reg_date:
        s = re.sub(r'_?' + reg_date + r'(\.csv|\.txt|\.hwp)?$', '', s)
        s = s.replace(f'_{reg_date}', '').replace(reg_date, '')
    
    reg_name = normalize_regulation_name(s)
    return reg_name, reg_date

def _safe_str(val, default: str = "") -> str:
    """pandas NaN / None 값을 안전하게 빈 문자열 또는 기본값으로 치환"""
    if val is None or pd.isna(val):
        return default
    s = str(val).strip()
    return default if s.lower() == "nan" else s

def generate_key(row):
    return (
        f"{_safe_str(row.get('장번호'), '0')}_"
        f"{_safe_str(row.get('조'), '0')}_"
        f"{_safe_str(row.get('항'), '0')}_"
        f"{_safe_str(row.get('호'), '0')}_"
        f"{_safe_str(row.get('목'), '0')}"
    )

def build_unique_keys(df: pd.DataFrame) -> list:
    """단일 규정 데이터프레임 내 고유키 생성 및 중복 키 고유화 (부칙 등 동일 조항 번호 반복 대응)"""
    for col in ['장번호', '조', '항', '호', '목']:
        if col not in df.columns:
            df[col] = "0"
    key_counts = {}
    unique_keys = []
    for _, row in df.iterrows():
        base_key = generate_key(row)
        if base_key in key_counts:
            key_counts[base_key] += 1
            unique_keys.append(f"{base_key}_{key_counts[base_key]}")
        else:
            key_counts[base_key] = 0
            unique_keys.append(base_key)
    return unique_keys

def load_files():
    init_db()
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)
        return -1, 0

    conn = get_connection()
    cursor = conn.cursor()
    
    existing = set()
    try:
        cursor.execute("SELECT DISTINCT regulation_name, reg_date FROM regulation_history")
        for row in cursor.fetchall(): existing.add((row[0], row[1]))
    except Exception:
        pass

    files = glob.glob(os.path.join(DATA_DIR, "*.csv"))
    count = 0
    skipped = 0
    batch_data = []
    
    for filepath in files:
        reg_name, reg_date = parse_filename_info(filepath)
        if not reg_date: continue

        if (reg_name, reg_date) in existing:
            skipped += 1
            continue

        try:
            df = pd.read_csv(filepath)
            df['unique_key'] = build_unique_keys(df)
            
            for _, row in df.iterrows():
                batch_data.append((
                    reg_name, reg_date, row['unique_key'],
                    _safe_str(row.get('참조번호', '')),
                    _safe_str(row.get('조명', '')),
                    _safe_str(row.get('내용', ''))
                ))
            
            if len(batch_data) >= 1000:
                _insert_history_batch(cursor, batch_data)
                batch_data = []
            
            count += 1
        except Exception:
            pass
            
    if batch_data:
        _insert_history_batch(cursor, batch_data)
        
    conn.commit()
    conn.close()
    if count > 0:
        clear_db_cache()
    
    return count, skipped

def export_db_to_excel(raise_on_error: bool = False):
    """전체 DB를 고속 스트리밍 OOXML(.xlsx)로 백업 (저메모리·고속, id 없는 테이블·TIMESTAMPTZ·제어문자 안전 처리)."""
    conn = get_connection()
    conn_is_pg = not isinstance(conn, sqlite3.Connection)
    try:
        cursor = conn.cursor()
        if conn_is_pg:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='public' AND table_type='BASE TABLE' "
                "ORDER BY table_name;"
            )
        else:
            cursor.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name;"
            )
        tables = [row[0] for row in cursor.fetchall() if row and row[0] and not row[0].startswith("sqlite_")]

        output = io.BytesIO()
        sheet_names = []
        used_sheet_names = set()
        needs_esc = _OOXML_NEEDS_ESC_RE.search
        esc_map = _OOXML_TEXT_MAP
        fmt_cell = _format_ooxml_cell
        fmt_str = _format_ooxml_str_cell
        ws_open_bytes = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        )
        ws_close_bytes = b"</sheetData></worksheet>"

        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            def _open_sheet(s_name: str, header_xml: bytes):
                sheet_names.append(s_name)
                sf = zf.open(f"xl/worksheets/sheet{len(sheet_names)}.xml", "w", force_zip64=True)
                sf.write(ws_open_bytes)
                sf.write(header_xml)
                return sf

            def _close_sheet(sf):
                sf.write(ws_close_bytes)
                sf.close()

            for t_name in tables:
                t_quoted = t_name.replace('"', '""')

                # id 컬럼이 없는 테이블(krx_regulation_catalog, krx_revision_metadata 등)에서도 안전하게 정렬 키 선택
                cursor.execute(f'SELECT * FROM "{t_quoted}" LIMIT 0')
                col_names = [desc[0] for desc in (cursor.description or [])]
                col_letters = [_excel_col_letter(i) for i in range(len(col_names))]
                col_range = range(len(col_names))

                order_col = next((c for c in ("id", "bookid", "obookid") if c in col_names), None)
                if order_col:
                    order_quoted = order_col.replace('"', '""')
                    cursor.execute(f'SELECT * FROM "{t_quoted}" ORDER BY "{order_quoted}"')
                else:
                    cursor.execute(f'SELECT * FROM "{t_quoted}"')

                header_cells = "".join(
                    fmt_str(f"{col_letters[i]}1", str(col_names[i] or "")) for i in col_range
                )
                header_xml = f'<row r="1">{header_cells}</row>'.encode("utf-8", errors="replace")

                part_idx = 1
                sf = _open_sheet(_make_unique_sheet_name(t_name, used_sheet_names), header_xml)
                rows_in_sheet = 0
                buf = []
                buf_append = buf.append
                try:
                    while True:
                        batch = cursor.fetchmany(5000)
                        if not batch:
                            break
                        for row in batch:
                            if rows_in_sheet >= _EXCEL_MAX_DATA_ROWS:
                                if buf:
                                    sf.write("".join(buf).encode("utf-8", errors="replace"))
                                    buf.clear()
                                _close_sheet(sf)
                                part_idx += 1
                                sf = _open_sheet(
                                    _make_unique_sheet_name(t_name, used_sheet_names, suffix=f"_{part_idx}"),
                                    header_xml,
                                )
                                rows_in_sheet = 0

                            rows_in_sheet += 1
                            r_str = str(rows_in_sheet + 1)
                            parts = [f'<row r="{r_str}">']
                            pa = parts.append
                            for i in col_range:
                                v = row[i]
                                if v is None:
                                    continue
                                tv = type(v)
                                ref = col_letters[i] + r_str
                                if tv is str:
                                    if len(v) > _EXCEL_MAX_CELL_CHARS:
                                        pa(fmt_str(ref, v))
                                    else:
                                        esc = v.translate(esc_map) if needs_esc(v) else v
                                        if esc and (esc[0].isspace() or esc[-1].isspace() or "\n" in esc or "\t" in esc):
                                            pa(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{esc}</t></is></c>')
                                        else:
                                            pa(f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
                                elif tv is int:
                                    pa(f'<c r="{ref}"><v>{v}</v></c>')
                                else:
                                    cell_xml = fmt_cell(ref, v)
                                    if cell_xml:
                                        pa(cell_xml)
                            pa("</row>")
                            buf_append("".join(parts))
                            if len(buf) >= 2000:
                                sf.write("".join(buf).encode("utf-8", errors="replace"))
                                buf.clear()
                    if buf:
                        sf.write("".join(buf).encode("utf-8", errors="replace"))
                        buf.clear()
                    sf.write(ws_close_bytes)
                finally:
                    try:
                        sf.close()
                    except Exception:
                        pass

            if not sheet_names:
                empty_hdr = (
                    '<row r="1"><c r="A1" t="inlineStr"><is><t>안내</t></is></c></row>'
                    '<row r="2"><c r="A2" t="inlineStr"><is><t>테이블이 없습니다.</t></is></c></row>'
                ).encode("utf-8")
                sf = _open_sheet("empty", empty_hdr)
                _close_sheet(sf)

            n_sheets = len(sheet_names)
            overrides = "".join(
                f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for i in range(1, n_sheets + 1)
            )
            content_types = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                f"{overrides}</Types>"
            ).encode("utf-8")

            sheet_rels = "".join(
                f'<Relationship Id="rId{i}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{i}.xml"/>'
                for i in range(1, n_sheets + 1)
            )
            wb_rels = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f"{sheet_rels}"
                f'<Relationship Id="rId{n_sheets + 1}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
                f'Target="styles.xml"/></Relationships>'
            ).encode("utf-8")

            sheet_tags = "".join(
                f'<sheet name="{html.escape(name, quote=True)}" sheetId="{i}" r:id="rId{i}"/>'
                for i, name in enumerate(sheet_names, start=1)
            )
            wb_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f"<sheets>{sheet_tags}</sheets></workbook>"
            ).encode("utf-8")

            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", _OOXML_RELS_XML)
            zf.writestr("xl/styles.xml", _OOXML_STYLES_XML)
            zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            zf.writestr("xl/workbook.xml", wb_xml)

        return output.getvalue()
    except Exception:
        if conn_is_pg:
            try:
                conn.rollback()
            except Exception:
                pass
        if raise_on_error:
            raise
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


# =========================================================
# 3-1. 규정 파일 업로드 자동 처리 파이프라인 (HWP/TXT/CSV -> DB)
# =========================================================
# 파일명 가이드라인: "규정명_전문_YYYYMMDD.hwp" (또는 .txt, .csv)
#  - YYYYMMDD(8자리 개정일자)는 DB 등록에 반드시 필요합니다.
#  - '_전문_' 구분자를 사용하면 규정명이 정확하게 추출됩니다.
FILENAME_GUIDE = "규정명_전문_YYYYMMDD.hwp (또는 .txt, .csv)"
FILENAME_EXAMPLE = "유가증권시장 업무규정_전문_20240315.hwp"


def validate_regulation_filename(filename: str):
    """업로드된 파일명이 DB 등록 요건(8자리 개정일자 포함)을 만족하는지 검증."""
    name = unicodedata.normalize('NFC', os.path.splitext(os.path.basename(filename))[0])
    if not re.search(r'\d{8}', name):
        return False, "파일명에 개정일자(YYYYMMDD, 8자리 숫자)가 없습니다. (예: 규정명_전문_20240315.hwp)"
    return True, ""

validate_hwp_filename = validate_regulation_filename


def convert_single_hwp_to_txt(hwp_path: Path):
    """단일 HWP 파일을 TXT로 변환. pyhwp TextTransform 모듈을 사용하여 메모리 스트림 기반으로 안전하게 추출."""
    txt_path = hwp_path.with_suffix(".txt")
    try:
        from contextlib import closing
        from hwp5.hwp5txt import TextTransform, Hwp5File

        tt = TextTransform()
        with closing(Hwp5File(str(hwp_path))) as hwp5file:
            buf = io.BytesIO()
            tt.transform_hwp5_to_text(hwp5file, buf)
            text_content = buf.getvalue().decode('utf-8', errors='ignore')

        with open(txt_path, "w", encoding="utf-8") as dest:
            dest.write(text_content)
        return txt_path, None
    except Exception as e:
        return None, f"HWP 파싱 실패: {e}"


def load_single_csv(filepath: str, overwrite: bool = False, original_filename: str = None, file_size: int = 0):
    """단일 CSV를 DB에 증분 적재. 반환: {'status': inserted|updated|skipped|error, ...}"""
    init_db()
    reg_name, reg_date = parse_filename_info(filepath)
    if not reg_date:
        return {"status": "error", "message": "파일명에서 개정일자를 찾을 수 없습니다."}

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        sql_ph("SELECT 1 FROM regulation_history WHERE regulation_name=? AND reg_date=? LIMIT 1"),
        (reg_name, reg_date),
    )
    is_existing = cursor.fetchone() is not None
    if is_existing and not overwrite:
        conn.close()
        return {"status": "skipped", "reg_name": reg_name, "reg_date": reg_date}

    try:
        df = pd.read_csv(filepath)
        if df.empty:
            conn.close()
            return {"status": "error", "message": "파싱 결과가 0건입니다. 원본 파일 형식을 확인해주세요."}

        # 조, 항, 호, 목 누락 컬럼 기본값 보정 및 고유키 중복 해소
        df['unique_key'] = build_unique_keys(df)

        batch = [
            (reg_name, reg_date, row['unique_key'],
             _safe_str(row.get('참조번호', '')),
             _safe_str(row.get('조명', '')),
             _safe_str(row.get('내용', '')))
            for _, row in df.iterrows()
        ]

        # 덮어쓰기 시 기존 데이터 먼저 삭제하여 충돌 방지 및 완벽 갱신
        if is_existing and overwrite:
            cursor.execute(
                sql_ph("DELETE FROM regulation_history WHERE regulation_name=? AND reg_date=?"),
                (reg_name, reg_date)
            )

        _insert_history_batch(cursor, batch)

        # 영구 업로드 이력 로그 기록 (regulation_uploads)
        try:
            fname = original_filename or os.path.basename(filepath)
            fsize = file_size or (os.path.getsize(filepath) if os.path.exists(filepath) else 0)
            if is_postgres():
                cursor.execute(
                    "INSERT INTO regulation_uploads (filename, regulation_name, reg_date, clause_count, file_size) VALUES (%s, %s, %s, %s, %s)",
                    (fname, reg_name, reg_date, len(batch), fsize)
                )
            else:
                cursor.execute(
                    "INSERT INTO regulation_uploads (filename, regulation_name, reg_date, clause_count, file_size) VALUES (?, ?, ?, ?, ?)",
                    (fname, reg_name, reg_date, len(batch), fsize)
                )
        except Exception:
            pass

        conn.commit()
        conn.close()
        clear_db_cache()
        status_label = "updated" if (is_existing and overwrite) else "inserted"
        return {"status": status_label, "reg_name": reg_name, "reg_date": reg_date, "rows": len(batch)}
    except Exception as e:
        conn.close()
        return {"status": "error", "message": str(e)}


def process_uploaded_file(uploaded_file, overwrite: bool = False):
    """업로드된 파일(.hwp, .txt, .csv)을 파싱하여 DB(Supabase/SQLite)에 자동 적재."""
    filename = unicodedata.normalize('NFC', uploaded_file.name)
    result = {"filename": filename}
    ext = os.path.splitext(filename)[1].lower()

    # 1. 파일명 검증 (개정일자 필수)
    ok, msg = validate_regulation_filename(filename)
    if not ok:
        result.update(status="error", message=msg)
        return result

    # 2. 로컬 디스크에 임시/참고용 원본 저장
    os.makedirs(DATA_DIR, exist_ok=True)
    target_path = Path(DATA_DIR) / filename
    try:
        buffer = uploaded_file.getbuffer()
        file_size = len(buffer)
        with open(target_path, "wb") as f:
            f.write(buffer)
    except Exception as e:
        result.update(status="error", message=f"파일 임시 저장 실패: {e}")
        return result

    # 3. 확장자별 파싱 및 DB 적재 파이프라인
    if ext == ".hwp":
        if not HAS_PYHWP:
            result.update(status="error", message="pyhwp 라이브러리가 설치되어 있지 않습니다.")
            return result
        txt_path, err = convert_single_hwp_to_txt(target_path)
        if err:
            result.update(status="error", message=f"HWP→TXT 변환 실패: {err}")
            return result
        try:
            text = read_source_text(str(txt_path))
            df = parse_all(text)
            csv_path = txt_path.with_suffix(".csv")
            df.to_csv(csv_path, index=False, encoding="utf-8-sig")
        except Exception as e:
            result.update(status="error", message=f"TXT→CSV 변환 실패: {e}")
            return result
        return load_single_csv(str(csv_path), overwrite=overwrite, original_filename=filename, file_size=file_size)

    elif ext == ".txt":
        try:
            text = read_source_text(str(target_path))
            df = parse_all(text)
            csv_path = target_path.with_suffix(".csv")
            df.to_csv(csv_path, index=False, encoding="utf-8-sig")
        except Exception as e:
            result.update(status="error", message=f"TXT→CSV 변환 실패: {e}")
            return result
        return load_single_csv(str(csv_path), overwrite=overwrite, original_filename=filename, file_size=file_size)

    elif ext == ".csv":
        return load_single_csv(str(target_path), overwrite=overwrite, original_filename=filename, file_size=file_size)

    else:
        result.update(status="error", message=f"지원하지 않는 파일 형식입니다: {ext} (지원: .hwp, .txt, .csv)")
        return result

# 기존 호출 호환성 유지
process_uploaded_hwp = process_uploaded_file


@st.cache_data(ttl=600)
def get_recent_uploads(limit: int = 10):
    """DB에 영구 기록된 최근 업로드 이력 조회 - 캐시 적용"""
    safe_limit = max(1, min(int(limit), 100))
    conn = get_connection()
    try:
        q = sql_ph("SELECT filename, regulation_name, reg_date, clause_count, uploaded_at FROM regulation_uploads ORDER BY id DESC LIMIT ?")
        df = pd.read_sql(q, conn, params=(safe_limit,))
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def delete_regulation_revision(reg_name: str, reg_date: str, delete_local_files: bool = False):
    """DB에서 특정 규정의 특정 개정일자 데이터를 삭제.
    선택 시 '규정' 폴더의 로컬 참고 파일(.hwp, .txt, .csv)도 함께 삭제.
    반환: {'deleted_rows': int, 'deleted_files': list, 'status': 'success'|'error', 'message': str}
    """
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # 1. 삭제 대상 레코드 수 확인
        cursor.execute(
            sql_ph("SELECT COUNT(*) FROM regulation_history WHERE regulation_name=? AND reg_date=?"),
            (reg_name, reg_date)
        )
        row = cursor.fetchone()
        count = row[0] if row else 0
        if count == 0:
            conn.close()
            return {"status": "error", "message": "해당 규정 및 일자의 데이터가 DB에 존재하지 않습니다."}

        # 2. DB 레코드 삭제
        cursor.execute(
            sql_ph("DELETE FROM regulation_history WHERE regulation_name=? AND reg_date=?"),
            (reg_name, reg_date)
        )
        # 업로드 이력에서도 삭제
        try:
            cursor.execute(
                sql_ph("DELETE FROM regulation_uploads WHERE regulation_name=? AND reg_date=?"),
                (reg_name, reg_date)
            )
        except Exception:
            pass

        conn.commit()
        clear_db_cache()

        # 3. 로컬 파일 삭제 옵션 처리
        deleted_files = []
        if delete_local_files and os.path.exists(DATA_DIR):
            for ext in ['.hwp', '.txt', '.csv']:
                pattern = os.path.join(DATA_DIR, f"*{reg_name}*{reg_date}*{ext}")
                for f in glob.glob(pattern):
                    try:
                        os.remove(f)
                        deleted_files.append(os.path.basename(f))
                    except Exception:
                        pass

        return {
            "status": "success",
            "deleted_rows": count,
            "deleted_files": deleted_files,
            "reg_name": reg_name,
            "reg_date": reg_date
        }
    except Exception as e:
        conn.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()


def auto_sync_missing_hwps():
    """'규정' 폴더의 .hwp 파일 중 DB에 누락된 규정을 감지하여 자동으로 변환 및 DB 적재.
    앱 시작 시 1회 실행되어 항상 최신 DB 데이터를 보장합니다.
    """
    if not os.path.exists(DATA_DIR):
        return 0, 0, []

    conn = get_connection()
    cursor = conn.cursor()
    existing_pairs = set()
    try:
        cursor.execute("SELECT DISTINCT regulation_name, reg_date FROM regulation_history")
        for row in cursor.fetchall():
            existing_pairs.add((row[0], row[1]))
    except Exception:
        pass
    finally:
        conn.close()

    hwp_files = glob.glob(os.path.join(DATA_DIR, "*.hwp"))
    if not hwp_files:
        return 0, 0, []

    inserted_count = 0
    error_count = 0
    synced_items = []

    for hwp_path_str in hwp_files:
        reg_name, reg_date = parse_filename_info(hwp_path_str)
        if not reg_date:
            continue
        if (reg_name, reg_date) in existing_pairs:
            continue

        # DB에 없음 -> 자동 파싱 및 DB 적재 파이프라인 가동
        hwp_path = Path(hwp_path_str)
        txt_path, err = convert_single_hwp_to_txt(hwp_path)
        if err:
            error_count += 1
            continue

        try:
            text = read_source_text(str(txt_path))
            df = parse_all(text)
            csv_path = txt_path.with_suffix(".csv")
            df.to_csv(csv_path, index=False, encoding="utf-8-sig")

            res = load_single_csv(
                str(csv_path),
                overwrite=False,
                original_filename=hwp_path.name,
                file_size=hwp_path.stat().st_size
            )
            if res.get("status") in ("inserted", "updated"):
                inserted_count += 1
                synced_items.append((reg_name, reg_date, res.get("rows", 0)))
                existing_pairs.add((reg_name, reg_date))
            else:
                error_count += 1
        except Exception:
            error_count += 1

    return inserted_count, error_count, synced_items


@st.cache_resource
def ensure_db_initialized(is_pg_mode: bool):
    """앱 기동 시 DB 초기화, 레거시 데이터 정규화, 누락된 HWP 파일 자동 동기화 1회 보장 (DB 모드별 개별 캐싱)"""
    init_db()
    ins, err, items = auto_sync_missing_hwps()
    return {"inserted": ins, "errors": err, "items": items}


# =========================================================
# 4. 캐싱된 고속 쿼리 함수군 (@st.cache_data)
# =========================================================
def _build_exact_ref_sql(variants: list, col_expr: str = "ref_no"):
    """조항 번호 변형 목록에 대해 가지조/가지호 오탐을 줄이는 SQL 후보 조건 생성"""
    conds = []
    params = []
    for v in variants:
        conds.append(f"({col_expr} = ? OR {col_expr} LIKE ?)")
        params.extend([v, f"{v}%"])
    return "(" + " OR ".join(conds) + ")", params

def _filter_df_by_exact_ref(df: pd.DataFrame, clean_ref: str, col_name: str = "ref_no") -> pd.DataFrame:
    """
    SQL LIKE 후보군 중 경계 정밀 정규식으로 실제 일치 조항 및 그 하위 항·호·목만 필터링.
    - '제20조' 조회 시 '제20조의2'~'제20조의8' 제외
    - '제26조제1항제2호' 조회 시 '제26조제1항제2호의2' 제외
    """
    if df is None or df.empty or not clean_ref:
        return df
    pat = re.compile(r"^\s*" + build_clause_pattern(clean_ref).pattern)
    mask = df[col_name].fillna("").astype(str).map(lambda x: bool(pat.match(x)))
    return df[mask].copy()

@st.cache_data(ttl=1800)
def get_addendum_cutoffs() -> dict:
    """
    각 (regulation_name, reg_date)별로 본칙이 끝나고 부칙·별지서식이 시작되는 최초 row id를 산출.
    - 본칙 조항 번호는 제1조부터 단조 증가하며, 부칙/서식 진입 시 제1조(또는 하위 번호)로 다시 감소함.
    - 제1조~제5조 인덱스 스캔만으로 전체 테이블 풀스캔 없이 수십 ms 내에 100% 정확한 경계를 계산.
    """
    conn = get_connection()
    try:
        q = """
            SELECT id, regulation_name, reg_date, ref_no
            FROM regulation_history
            WHERE ref_no IN ('제1조', '제2조', '제3조', '제4조', '제5조')
               OR ref_no LIKE '제1조제%' OR ref_no LIKE '제1조의%'
               OR ref_no LIKE '제2조제%' OR ref_no LIKE '제2조의%'
               OR ref_no LIKE '제3조제%' OR ref_no LIKE '제3조의%'
               OR ref_no LIKE '제4조제%' OR ref_no LIKE '제4조의%'
               OR ref_no LIKE '제5조제%' OR ref_no LIKE '제5조의%'
            ORDER BY regulation_name, reg_date, id
        """
        df = pd.read_sql(q, conn)
    except Exception:
        return {}
    finally:
        conn.close()

    if df.empty:
        return {}

    cutoffs = {}
    cur_key = None
    max_art = 0
    bare_art1_seen = False
    for row in df.itertuples(index=False):
        key = (row.regulation_name, row.reg_date)
        if key != cur_key:
            cur_key = key
            max_art = 0
            bare_art1_seen = False
        if key in cutoffs:
            continue
        m = re.match(r"^제(\d+)조", str(row.ref_no or ""))
        if not m:
            continue
        art_n = int(m.group(1))
        if art_n < max_art or (row.ref_no == "제1조" and bare_art1_seen):
            cutoffs[key] = int(row.id)
        else:
            if art_n > max_art:
                max_art = art_n
            if row.ref_no == "제1조":
                bare_art1_seen = True
    return cutoffs

def _attach_occurrence_rank(
    df: pd.DataFrame,
    reg_name: str = None,
    reg_date: str = None,
    date_col: str = "reg_date",
    ref_col: str = "ref_no",
) -> pd.DataFrame:
    """
    문서 내 실제 본칙/부칙 경계(get_addendum_cutoffs)와 id를 사용하여
    단일 조항 부분 조회 시에도 본칙(occ_idx=0, is_addendum=False)과 부칙(occ_idx>=1, is_addendum=True)을 100% 정확히 분리.
    """
    if df is None or df.empty:
        return df
    out = df.copy()
    has_id = "id" in out.columns
    has_reg_col = "regulation_name" in out.columns
    has_date_col = date_col in out.columns

    if has_id and (has_reg_col or reg_name) and (has_date_col or reg_date):
        cutoffs = get_addendum_cutoffs()
        if not has_reg_col and not has_date_col:
            cid = cutoffs.get((reg_name, reg_date))
            out["is_addendum"] = (out["id"].astype(int) >= cid) if cid is not None else False
        elif has_reg_col and has_date_col:
            out["is_addendum"] = [
                bool((cid := cutoffs.get((rn, rd))) is not None and int(rid) >= cid)
                for rid, rn, rd in zip(out["id"], out["regulation_name"], out[date_col])
            ]
        elif has_date_col:
            out["is_addendum"] = [
                bool((cid := cutoffs.get((reg_name, rd))) is not None and int(rid) >= cid)
                for rid, rd in zip(out["id"], out[date_col])
            ]
        else:
            out["is_addendum"] = [
                bool((cid := cutoffs.get((rn, reg_date))) is not None and int(rid) >= cid)
                for rid, rn in zip(out["id"], out["regulation_name"])
            ]

        # 본칙은 occ_idx = 0, 부칙은 동일 (규정, 일자, 조항) 내 등장 순번 1, 2, ...
        out["occ_idx"] = 0
        add_mask = out["is_addendum"]
        if add_mask.any():
            grp_cols = []
            if has_reg_col:
                grp_cols.append("regulation_name")
            if has_date_col:
                grp_cols.append(date_col)
            grp_cols.append(ref_col)
            out.loc[add_mask, "occ_idx"] = out.loc[add_mask].groupby(grp_cols).cumcount() + 1
    else:
        if has_date_col:
            out["occ_idx"] = out.groupby([date_col, ref_col]).cumcount()
        else:
            out["occ_idx"] = out.groupby(ref_col).cumcount()
        out["is_addendum"] = out["occ_idx"] > 0

    return out

@st.cache_data(ttl=600)
def get_menu1_summary():
    """메뉴 1: 시스템 DB 등록 규정 요약 집계 - 캐시 적용"""
    conn = get_connection()
    try:
        q = """
            SELECT 
                regulation_name AS "규정명",
                COUNT(DISTINCT reg_date) AS "개정본 수",
                MAX(reg_date) AS "최신 개정일자",
                COUNT(*) AS "총 조항(레코드) 수"
            FROM regulation_history
            GROUP BY regulation_name
            ORDER BY regulation_name
        """
        return pd.read_sql(q, conn)
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_menu2_history(target_reg):
    """메뉴 2: 특정 규정의 개정 히스토리 조회 - 캐시 적용"""
    conn = get_connection()
    try:
        q = sql_ph("""
            SELECT 
                reg_date AS "개정일자",
                COUNT(*) AS "등록 조항 수"
            FROM regulation_history 
            WHERE regulation_name=? 
            GROUP BY reg_date 
            ORDER BY reg_date DESC
        """)
        return pd.read_sql(q, conn, params=(target_reg,))
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_revision_diff(
    target_reg: str,
    old_date: str,
    new_date: str,
    include_addendum: bool = False,
    ignore_revision_tags: bool = False,
) -> dict:
    """
    메뉴 2: 동일 규정의 두 개정일자 간 전체 신구대조표 자동 비교.
    - 본칙/부칙 경계를 id 기반으로 정확히 분리 (기본값: 본칙만 비교, 선택 시 부칙 포함)
    - '제34조의2 삭제 <...>' 형태의 삭제 흔적 조항이 '신설'로 오분류되지 않도록 정밀 처리
    - 단순 띄어쓰기/마침표 차이 및(선택 시) '<개정 ...>' 연혁 부기만의 차이 자동 무시
    """
    conn = get_connection()
    try:
        q = sql_ph("""
            SELECT id, reg_date, ref_no, article_title, content
            FROM regulation_history
            WHERE regulation_name = ? AND reg_date IN (?, ?)
            ORDER BY reg_date, id
        """)
        df = pd.read_sql(q, conn, params=(target_reg, old_date, new_date))
    finally:
        conn.close()

    if df.empty:
        return {"items": [], "counts": {"신설": 0, "변경": 0, "삭제": 0, "유지": 0}}

    df_old = _attach_occurrence_rank(
        df[df["reg_date"] == old_date].sort_values("id"),
        reg_name=target_reg,
        date_col="reg_date",
    )
    df_new = _attach_occurrence_rank(
        df[df["reg_date"] == new_date].sort_values("id"),
        reg_name=target_reg,
        date_col="reg_date",
    )

    if not include_addendum:
        df_old = df_old[~df_old["is_addendum"]]
        df_new = df_new[~df_new["is_addendum"]]

    def _build_clause_map(sub_df: pd.DataFrame) -> dict:
        cmap = {}
        for ref_no, occ_idx, art_title, content in zip(
            sub_df["ref_no"], sub_df["occ_idx"], sub_df["article_title"], sub_df["content"]
        ):
            k = (ref_no, int(occ_idx))
            t_val = art_title or ""
            c_val = repair_hwp_garbled_text(content or "")
            if k in cmap:
                prev_t, prev_c = cmap[k]
                cmap[k] = (prev_t or t_val, f"{prev_c}\n{c_val}".strip())
            else:
                cmap[k] = (t_val, c_val)
        return cmap

    old_map = _build_clause_map(df_old)
    new_map = _build_clause_map(df_new)

    all_keys = sorted(
        set(old_map.keys()) | set(new_map.keys()),
        key=lambda k: (k[1], natural_ref_sort_key(k[0]))
    )

    items = []
    counts = {"신설": 0, "변경": 0, "삭제": 0, "유지": 0}
    for ref_no, occ_idx in all_keys:
        in_old = (ref_no, occ_idx) in old_map
        in_new = (ref_no, occ_idx) in new_map
        suffix = f" [부칙{'' if occ_idx == 1 else f' #{occ_idx}'}]" if occ_idx > 0 else ""
        label = f"{ref_no}{suffix}"

        if not in_old and in_new:
            t_new, c_new = new_map[(ref_no, occ_idx)]
            if is_deleted_clause(t_new, c_new):
                # 하위 항·호가 구법에 존재했다가 삭제되며 상위 '제X조 삭제' 흔적 행이 생긴 경우:
                # 하위 조항들이 이미 '삭제'로 집계되므로 '신설'로 오분류하지 않고 건너뜀
                sub_pat = re.compile(r"^\s*" + build_clause_pattern(ref_no).pattern)
                had_active_sub = any(
                    ok_occ == occ_idx and ok_ref != ref_no and sub_pat.match(ok_ref)
                    and not is_deleted_clause(*old_map[(ok_ref, ok_occ)])
                    for ok_ref, ok_occ in old_map
                )
                if not had_active_sub:
                    counts["유지"] += 1
                continue
            counts["신설"] += 1
            items.append({
                "status": "신설", "ref_no": ref_no, "occ_idx": occ_idx, "label": label,
                "title": t_new, "old_content": "", "new_content": c_new
            })
        elif in_old and not in_new:
            t_old, c_old = old_map[(ref_no, occ_idx)]
            if is_deleted_clause(t_old, c_old):
                # 이미 '삭제' 흔적이었던 행이 사라진 경우(조항 부활 등)는 실제 조문 삭제가 아님
                continue
            counts["삭제"] += 1
            items.append({
                "status": "삭제", "ref_no": ref_no, "occ_idx": occ_idx, "label": label,
                "title": t_old, "old_content": c_old, "new_content": ""
            })
        else:
            t_old, c_old = old_map[(ref_no, occ_idx)]
            t_new, c_new = new_map[(ref_no, occ_idx)]
            old_del = is_deleted_clause(t_old, c_old)
            new_del = is_deleted_clause(t_new, c_new)
            if old_del and new_del:
                counts["유지"] += 1
            elif not old_del and new_del:
                counts["삭제"] += 1
                items.append({
                    "status": "삭제", "ref_no": ref_no, "occ_idx": occ_idx, "label": label,
                    "title": t_old if t_old and t_old != "삭제" else t_new,
                    "old_content": c_old, "new_content": ""
                })
            elif old_del and not new_del:
                counts["신설"] += 1
                items.append({
                    "status": "신설", "ref_no": ref_no, "occ_idx": occ_idx, "label": label,
                    "title": t_new, "old_content": "", "new_content": c_new
                })
            elif is_substantive_change(c_old, c_new, ignore_revision_tags=ignore_revision_tags):
                counts["변경"] += 1
                items.append({
                    "status": "변경", "ref_no": ref_no, "occ_idx": occ_idx, "label": label,
                    "title": t_new or t_old, "old_content": c_old, "new_content": c_new
                })
            else:
                counts["유지"] += 1

    return {"items": items, "counts": counts}

@st.cache_data(ttl=600)
def get_menu3_full_text(target_reg, date):
    """메뉴 3: 특정 규정 전문 조회 - 본칙/부칙 자동 구분 및 HWP 깨진 기호 복원 포함"""
    conn = get_connection()
    try:
        q = sql_ph(
            'SELECT id, ref_no as "조항", article_title as "조명", content as "내용" '
            'FROM regulation_history WHERE regulation_name=? AND reg_date=? ORDER BY id'
        )
        df = pd.read_sql(q, conn, params=(target_reg, date))
        if df.empty:
            return df
        df = _attach_occurrence_rank(df, reg_name=target_reg, reg_date=date, ref_col="조항")
        df["구분"] = df["is_addendum"].map(lambda x: "부칙" if x else "본칙")
        df["내용"] = df["내용"].fillna("").map(repair_hwp_garbled_text)
        return df[["구분", "조항", "조명", "내용", "is_addendum"]]
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_menu4_history(target, ref):
    """메뉴 4: 조항 변경 이력 추적 - 정밀 경계 매칭 및 본칙/부칙 정확 분리"""
    conn = get_connection()
    try:
        clean_ref = normalize_article_query(ref)
        variants = get_hang_variants(clean_ref) or [clean_ref]
        conds, params_art = _build_exact_ref_sql(variants, "ref_no")
        q = f"""
            SELECT id, reg_date, ref_no, article_title, content, unique_key
            FROM regulation_history
            WHERE regulation_name=? AND {conds}
            ORDER BY reg_date, id
        """
        df = pd.read_sql(sql_ph(q), conn, params=[target] + params_art)
        df = _filter_df_by_exact_ref(df, clean_ref, col_name="ref_no")
        if not df.empty:
            df["content"] = df["content"].fillna("").map(repair_hwp_garbled_text)
        return _attach_occurrence_rank(df, reg_name=target, date_col="reg_date", ref_col="ref_no")
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_menu5_detail(target, date, ref):
    """메뉴 5: 특정 시점 조항 상세 조회 - 정밀 경계 매칭 및 본칙/부칙 정확 분리"""
    conn = get_connection()
    try:
        clean_ref = normalize_article_query(ref)
        variants = get_hang_variants(clean_ref) or [clean_ref]
        conds, params_art = _build_exact_ref_sql(variants, "ref_no")
        q = f"""
            SELECT id, ref_no AS "조항", article_title AS "조명", content AS "내용"
            FROM regulation_history
            WHERE regulation_name=? AND reg_date=? AND {conds}
            ORDER BY id
        """
        df = pd.read_sql(sql_ph(q), conn, params=[target, date] + params_art)
        df = _filter_df_by_exact_ref(df, clean_ref, col_name="조항")
        if df.empty:
            return df
        df = _attach_occurrence_rank(df, reg_name=target, reg_date=date, ref_col="조항")
        df["구분"] = df["is_addendum"].map(lambda x: "부칙" if x else "본칙")
        df["내용"] = df["내용"].fillna("").map(repair_hwp_garbled_text)
        return df[["구분", "조항", "조명", "내용", "is_addendum"]]
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_menu6_keyword_search(target, keyword, latest, search_scope: str = "all"):
    """
    메뉴 6: 통합 키워드 검색
    - 복합 검색(AND/OR/NOT) 및 원문자/숫자 항(1~50항) 상호 호환
    - 검색 범위 선택 지원: 'all'(본문+조명+조항번호), 'title'(조명만), 'ref_no'(조항번호만)
    - 본칙/부칙(is_addendum) 자동 태깅
    """
    conn = get_connection()
    try:
        or_groups, not_terms = parse_search_query(keyword)
        if not or_groups and not not_terms:
            return pd.DataFrame()

        like_op = "ILIKE" if is_postgres() else "LIKE"
        not_like_op = "NOT ILIKE" if is_postgres() else "NOT LIKE"
        p = []

        def _pos_expr(v: str):
            if search_scope == "title":
                p.append(f"%{v}%")
                return f"(article_title {like_op} ?)"
            if search_scope == "ref_no":
                p.append(f"%{v}%")
                return f"(ref_no {like_op} ?)"
            p.extend([f"%{v}%", f"%{v}%", f"%{v}%"])
            return f"(content {like_op} ? OR article_title {like_op} ? OR ref_no {like_op} ?)"

        def _neg_expr(nv: str):
            if search_scope == "title":
                p.append(f"%{nv}%")
                return f"(COALESCE(article_title, '') {not_like_op} ?)"
            if search_scope == "ref_no":
                p.append(f"%{nv}%")
                return f"(COALESCE(ref_no, '') {not_like_op} ?)"
            p.extend([f"%{nv}%", f"%{nv}%", f"%{nv}%"])
            return f"(COALESCE(content, '') {not_like_op} ? AND COALESCE(article_title, '') {not_like_op} ? AND COALESCE(ref_no, '') {not_like_op} ?)"

        or_clauses = []
        for and_terms in or_groups:
            and_clauses = []
            for term in and_terms:
                vars_list = get_hang_variants(term) or [term]
                term_sub = [_pos_expr(v) for v in vars_list]
                and_clauses.append(f"({' OR '.join(term_sub)})")
            if and_clauses:
                or_clauses.append(f"({' AND '.join(and_clauses)})")

        not_clauses = []
        for n_term in not_terms:
            n_vars = get_hang_variants(n_term) or [n_term]
            for nv in n_vars:
                not_clauses.append(_neg_expr(nv))

        where_parts = []
        if or_clauses:
            where_parts.append(f"({' OR '.join(or_clauses)})")
        if not_clauses:
            where_parts.append(f"({' AND '.join(not_clauses)})")

        where_expr = " AND ".join(where_parts) if where_parts else "1=1"

        q = f"SELECT id, regulation_name, reg_date, ref_no, article_title, content FROM regulation_history WHERE ({where_expr})"
        if target != "전체 규정 (All)":
            q += " AND regulation_name = ?"
            p.append(target)

        if latest:
            q += """
                AND (regulation_name, reg_date) IN (
                    SELECT regulation_name, MAX(reg_date)
                    FROM regulation_history
                    GROUP BY regulation_name
                )
            """
        q += " ORDER BY regulation_name, reg_date DESC, id"
        df = pd.read_sql(sql_ph(q), conn, params=p)
        if df.empty:
            return df
        df = _attach_occurrence_rank(df, date_col="reg_date", ref_col="ref_no")
        df["구분"] = df["is_addendum"].map(lambda x: "부칙" if x else "본칙")
        df["content"] = df["content"].fillna("").map(repair_hwp_garbled_text)
        return df[["regulation_name", "reg_date", "구분", "ref_no", "article_title", "content", "is_addendum"]]
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_target_article_content(target_reg: str, target_art: str, latest_only: bool = True):
    """메뉴 7: 관심 조항 번호에 따른 원문 내용 조회 (정밀 경계 매칭 및 본칙/부칙 정확 분리)"""
    conn = get_connection()
    try:
        clean_art = normalize_article_query(target_art)
        variants = get_hang_variants(clean_art) or [clean_art]
        col_expr = "h.ref_no" if latest_only else "ref_no"
        art_condition, params_art = _build_exact_ref_sql(variants, col_expr)

        if latest_only:
            query = f"""
                WITH LatestDate AS (
                    SELECT MAX(reg_date) as max_date 
                    FROM regulation_history 
                    WHERE regulation_name = ?
                )
                SELECT h.id, h.reg_date, h.ref_no, h.article_title, h.content
                FROM regulation_history h
                JOIN LatestDate ld ON h.regulation_name = ? AND h.reg_date = ld.max_date
                WHERE {art_condition}
                ORDER BY h.id
            """
            params = [target_reg, target_reg] + params_art
        else:
            query = f"""
                SELECT id, reg_date, ref_no, article_title, content
                FROM regulation_history
                WHERE regulation_name = ? AND {art_condition}
                ORDER BY reg_date DESC, id
            """
            params = [target_reg] + params_art

        df = pd.read_sql(sql_ph(query), conn, params=params)
        df = _filter_df_by_exact_ref(df, clean_art, col_name="ref_no")
        if not df.empty:
            df["content"] = df["content"].fillna("").map(repair_hwp_garbled_text)
        df = _attach_occurrence_rank(df, reg_name=target_reg, date_col="reg_date", ref_col="ref_no")
        return clean_art, df
    finally:
        conn.close()

@st.cache_data(ttl=600)
def get_menu7_reference_analysis(target_reg: str, target_art: str, latest_only: bool):
    """
    메뉴 7: 고정밀 조항 인용 및 역참조 분석 (캐싱).
    - 가지조/가지호 경계 보호 (제20조 vs 제20조의2, 제2호 vs 제2호의2)
    - 연속 조항 열거 문맥 상속 ('규정 제6조제2항, 제25조')
    - '같은 조 제N항' / '동조 제N항' 대명사 문맥 복원
    - 공백 없는 타 규정명('유가증권시장업무규정') 및 동일 시장 내 약칭('업무규정') 인식
    - '같은 규정' 선행 법규 복원, 조문 범위 인용('제23조 내지 제25조'), 본칙/부칙 자동 태깅 지원
    """
    clean_art = normalize_article_query(target_art)
    variants = get_hang_variants(clean_art) or [clean_art]
    is_rule = "시행세칙" in target_reg
    partner_reg_name = (
        target_reg.replace(" 시행세칙", "").replace("시행세칙", "").strip()
        if is_rule else f"{target_reg} 시행세칙"
    )

    is_single_article = parse_article_num_key(clean_art) is not None
    base_art = extract_base_article(clean_art)
    prefix_tbl = "h." if latest_only else ""

    art_likes = [f"%{v}%" for v in variants]
    art_cond = " OR ".join([f"{prefix_tbl}content LIKE ?" for _ in art_likes])
    if is_single_article:
        cand_cond = f"(({art_cond}) OR {prefix_tbl}content LIKE ? OR {prefix_tbl}content LIKE ?)"
        cand_params = art_likes + ["%부터%조까지%", "%내지%조%"]
    elif base_art and base_art != clean_art:
        # 하위 항·호 검색 시 '제20조의2제1항 ... 같은 조 제2항' 대명사 인용 후보도 함께 탐색
        cand_cond = f"(({art_cond}) OR ({prefix_tbl}content LIKE ? AND ({prefix_tbl}content LIKE ? OR {prefix_tbl}content LIKE ?)))"
        cand_params = art_likes + [f"%{base_art}%", "%같은%조%", "%동조%"]
    else:
        cand_cond = f"({art_cond})"
        cand_params = art_likes

    target_nospace = re.sub(r"\s+", "", target_reg)
    target_short = target_reg.split()[-1]
    ext_name_likes = [f"%{target_reg}%", f"%{target_nospace}%"]
    if not is_rule and len(target_short) >= 3 and target_short != target_reg:
        ext_name_likes.append(f"%{target_short}%")
    ext_name_cond = " OR ".join([f"{prefix_tbl}content LIKE ?" for _ in ext_name_likes])

    where_clause = f"""
        ({prefix_tbl}regulation_name = ? AND {cand_cond}) OR
        ({prefix_tbl}regulation_name = ? AND {cand_cond}) OR
        ({prefix_tbl}regulation_name != ? AND {prefix_tbl}regulation_name != ? AND {cand_cond} AND ({ext_name_cond}))
    """
    params = (
        [target_reg] + cand_params +
        [partner_reg_name] + cand_params +
        [target_reg, partner_reg_name] + cand_params + ext_name_likes
    )

    if latest_only:
        full_query = f"""
            WITH LatestDates AS (
                SELECT regulation_name, MAX(reg_date) as max_date
                FROM regulation_history
                GROUP BY regulation_name
            )
            SELECT h.id, h.regulation_name, h.reg_date, h.ref_no, h.article_title, h.content
            FROM regulation_history h
            JOIN LatestDates ld ON h.regulation_name = ld.regulation_name AND h.reg_date = ld.max_date
            WHERE {where_clause}
            ORDER BY h.regulation_name, h.id
        """
    else:
        full_query = f"""
            SELECT id, regulation_name, reg_date, ref_no, article_title, content
            FROM regulation_history
            WHERE {where_clause}
            ORDER BY regulation_name, reg_date DESC, id
        """

    conn = get_connection()
    try:
        df_cand = pd.read_sql(sql_ph(full_query), conn, params=params)
    finally:
        conn.close()

    if not df_cand.empty:
        df_cand = _attach_occurrence_rank(df_cand, date_col="reg_date", ref_col="ref_no")

    clause_pat = build_clause_pattern(clean_art)
    results_internal, results_partner, results_external = [], [], []

    for _, row in df_cand.iterrows():
        curr_reg = row["regulation_name"]
        content = repair_hwp_garbled_text(row["content"] or "")
        spans_by_cat, via_range = find_article_citations_in_text(
            content=content,
            clean_art=clean_art,
            curr_reg=curr_reg,
            target_reg=target_reg,
            partner_reg=partner_reg_name,
            clause_pat=clause_pat,
        )
        is_add = bool(row.get("is_addendum", False))
        row_dict = {
            "regulation_name": curr_reg,
            "reg_date": row["reg_date"],
            "구분": "부칙" if is_add else "본칙",
            "ref_no": row["ref_no"],
            "article_title": row["article_title"],
            "content": content,
        }
        if spans_by_cat["internal"]:
            results_internal.append({"row": row_dict, "spans": spans_by_cat["internal"], "is_range": via_range, "is_addendum": is_add})
        if spans_by_cat["partner"]:
            results_partner.append({"row": row_dict, "spans": spans_by_cat["partner"], "is_range": via_range, "is_addendum": is_add})
        if spans_by_cat["external"]:
            results_external.append({"row": row_dict, "spans": spans_by_cat["external"], "is_range": via_range, "is_addendum": is_add})

    return {
        "clean_art": clean_art,
        "partner_reg_name": partner_reg_name,
        "internal": results_internal,
        "partner": results_partner,
        "external": results_external,
    }

@st.cache_data(ttl=600)
def get_menu8_market_comparison(
    selected_regs: tuple,
    topic_kw: str,
    search_mode: str = "title_and_body",
    main_only: bool = True,
) -> dict:
    """
    메뉴 8: 복수 시장·규정 간 최신 조항 병렬 대조 쿼리.
    - 유가증권·코스닥·코넥스·파생상품 등 선택된 규정들의 최신본에서 동일 제도/주제어 조항을 추출하여 비교.
    - search_mode:
        * 'title_only': 조명(조항 제목)에 주제어가 포함된 조문 전체 비교 (제도 단위 정밀 대조)
        * 'title_and_body': 조명 또는 본문에 포함된 조항을 검색하되, 조명 일치 조항을 최상단에 배치
    """
    if not selected_regs or not topic_kw or not topic_kw.strip():
        return {"selected_regs": list(selected_regs), "latest_dates": {}, "by_reg": {}, "highlight_terms": []}

    or_groups, not_terms = parse_search_query(topic_kw)
    if not or_groups and not not_terms:
        return {"selected_regs": list(selected_regs), "latest_dates": {}, "by_reg": {}, "highlight_terms": []}

    like_op = "ILIKE" if is_postgres() else "LIKE"
    not_like_op = "NOT ILIKE" if is_postgres() else "NOT LIKE"
    reg_placeholders = ", ".join(["?" for _ in selected_regs])
    p = list(selected_regs)

    hl_terms = []
    or_clauses = []
    for and_terms in or_groups:
        and_clauses = []
        for term in and_terms:
            vars_list = get_hang_variants(term) or [term]
            hl_terms.extend(vars_list)
            sub = []
            for v in vars_list:
                if search_mode == "title_only":
                    sub.append(f"(h.article_title {like_op} ?)")
                    p.append(f"%{v}%")
                else:
                    sub.append(f"(h.article_title {like_op} ? OR h.content {like_op} ?)")
                    p.extend([f"%{v}%", f"%{v}%"])
            and_clauses.append(f"({' OR '.join(sub)})")
        if and_clauses:
            or_clauses.append(f"({' AND '.join(and_clauses)})")

    not_clauses = []
    for n_term in not_terms:
        n_vars = get_hang_variants(n_term) or [n_term]
        for nv in n_vars:
            if search_mode == "title_only":
                not_clauses.append(f"(COALESCE(h.article_title, '') {not_like_op} ?)")
                p.append(f"%{nv}%")
            else:
                not_clauses.append(f"(COALESCE(h.article_title, '') {not_like_op} ? AND COALESCE(h.content, '') {not_like_op} ?)")
                p.extend([f"%{nv}%", f"%{nv}%"])

    where_parts = []
    if or_clauses:
        where_parts.append(f"({' OR '.join(or_clauses)})")
    if not_clauses:
        where_parts.append(f"({' AND '.join(not_clauses)})")
    kw_where = " AND ".join(where_parts) if where_parts else "1=1"

    conn = get_connection()
    try:
        date_q = sql_ph(f"""
            SELECT regulation_name, MAX(reg_date) AS max_date
            FROM regulation_history
            WHERE regulation_name IN ({reg_placeholders})
            GROUP BY regulation_name
        """)
        df_dates = pd.read_sql(date_q, conn, params=list(selected_regs))
        latest_dates = {r["regulation_name"]: r["max_date"] for _, r in df_dates.iterrows()}

        q = sql_ph(f"""
            WITH LatestDates AS (
                SELECT regulation_name, MAX(reg_date) AS max_date
                FROM regulation_history
                WHERE regulation_name IN ({reg_placeholders})
                GROUP BY regulation_name
            )
            SELECT h.id, h.regulation_name, h.reg_date, h.ref_no, h.article_title, h.content
            FROM regulation_history h
            JOIN LatestDates ld ON h.regulation_name = ld.regulation_name AND h.reg_date = ld.max_date
            WHERE {kw_where}
            ORDER BY h.regulation_name, h.id
        """)
        df = pd.read_sql(q, conn, params=p)
    finally:
        conn.close()

    by_reg = {r: [] for r in selected_regs}
    if df.empty:
        return {"selected_regs": list(selected_regs), "latest_dates": latest_dates, "by_reg": by_reg, "highlight_terms": hl_terms}

    df = _attach_occurrence_rank(df, date_col="reg_date", ref_col="ref_no")
    if main_only:
        df = df[~df["is_addendum"]]

    hl_lower = [t.lower() for t in set(hl_terms) if t]
    for r_name in selected_regs:
        sub_df = df[df["regulation_name"] == r_name]
        if sub_df.empty:
            continue
        grouped = {}
        order_keys = []
        for _, row in sub_df.iterrows():
            is_add = bool(row["is_addendum"])
            b_art = extract_base_article(row["ref_no"])
            g_key = (is_add, b_art)
            t_str = str(row["article_title"] or "")
            c_str = repair_hwp_garbled_text(str(row["content"] or ""))
            title_hit = any(ht in t_str.lower() for ht in hl_lower)
            if g_key not in grouped:
                grouped[g_key] = {
                    "base_art": b_art,
                    "title": t_str,
                    "is_addendum": is_add,
                    "matched_in_title": title_hit,
                    "clauses": [],
                }
                order_keys.append(g_key)
            else:
                if title_hit:
                    grouped[g_key]["matched_in_title"] = True
                if not grouped[g_key]["title"] and t_str:
                    grouped[g_key]["title"] = t_str
            grouped[g_key]["clauses"].append({
                "ref_no": row["ref_no"],
                "title": t_str,
                "content": c_str,
            })

        # 조명(제목) 일치 조항을 먼저 배치하고, 동일 우선순위 내에서는 법령 자연 순서 유지
        sorted_groups = sorted(
            [grouped[k] for k in order_keys],
            key=lambda g: (0 if g["matched_in_title"] else 1, 1 if g["is_addendum"] else 0, natural_ref_sort_key(g["base_art"]))
        )
        by_reg[r_name] = sorted_groups

    return {
        "selected_regs": list(selected_regs),
        "latest_dates": latest_dates,
        "by_reg": by_reg,
        "highlight_terms": list(dict.fromkeys(hl_terms)),
    }


# =========================================================
# 5. UI 네비게이션 · 세션 상태 · URL 공유 · 메인 앱 렌더링
# =========================================================

QUICK_KEYWORDS = [
    "공매도",
    "유동성공급",
    "매매거래정지",
    "단일가매매",
    "가격제한폭 | 변동성",
    "상장폐지 | 정리매매",
]

MARKET_COMPARISON_PRESETS = {
    "업무규정 비교 (유가·코스닥·코넥스·파생)": [
        "유가증권시장 업무규정",
        "코스닥시장 업무규정",
        "코넥스시장 업무규정",
        "파생상품시장 업무규정",
    ],
    "업무규정 시행세칙 비교": [
        "유가증권시장 업무규정 시행세칙",
        "코스닥시장 업무규정 시행세칙",
        "코넥스시장 업무규정 시행세칙",
        "파생상품시장 업무규정 시행세칙",
    ],
    "상장규정 비교 (유가·코스닥·코넥스)": [
        "유가증권시장 상장규정",
        "코스닥시장 상장규정",
        "코넥스시장 상장규정",
    ],
    "상장규정 시행세칙 비교": [
        "유가증권시장 상장규정 시행세칙",
        "코스닥시장 상장규정 시행세칙",
        "코넥스시장 상장규정 시행세칙",
    ],
    "공시규정 비교 (유가·코스닥·코넥스)": [
        "유가증권시장 공시규정",
        "코스닥시장 공시규정",
        "코넥스시장 공시규정",
    ],
}

COMPARISON_TOPIC_CHIPS = [
    "유동성공급",
    "공매도",
    "매매거래정지",
    "시간외",
    "단일가",
    "휴장",
]

def _navigate_to(
    menu_key: str,
    reg: str = None,
    art: str = None,
    date: str = None,
    kw: str = None,
    auto_run: bool = True,
):
    """어느 메뉴에서든 다른 메뉴로 규정·조항·검색어를 자동 입력하여 즉시 이동"""
    st.session_state["_nav_pending"] = {
        "menu_key": menu_key,
        "reg": reg,
        "art": art,
        "date": date,
        "kw": kw,
        "auto_run": auto_run,
    }
    st.rerun()

def _record_recent_view(reg: str, art: str, menu_key: str):
    """최근 조회 조항 기록 (사이드바 빠른 복귀용, 최대 6개 유지)"""
    if not reg or not art:
        return
    history = list(st.session_state.get("recent_views", []))
    entry = {"reg": reg, "art": art, "menu_key": menu_key}
    history = [h for h in history if not (h["reg"] == reg and h["art"] == art and h["menu_key"] == menu_key)]
    history.insert(0, entry)
    st.session_state["recent_views"] = history[:6]

def _init_from_query_params():
    """최초 접속 시 URL 쿼리 파라미터(?menu=7&reg=...&art=...)를 읽어 해당 분석 화면으로 즉시 진입"""
    if st.session_state.get("_qp_initialized"):
        return
    st.session_state["_qp_initialized"] = True
    try:
        qp = st.query_params
        mkey = str(qp.get("menu", "")).strip()
        if mkey in MENU_NAMES:
            st.session_state["_nav_pending"] = {
                "menu_key": mkey,
                "reg": qp.get("reg"),
                "art": qp.get("art"),
                "date": qp.get("date"),
                "kw": qp.get("kw"),
                "auto_run": True,
            }
    except Exception:
        pass

def _sync_query_params(active_menu_label: str):
    """현재 활성 메뉴 및 검색 조건을 브라우저 URL 쿼리 파라미터에 동기화 (북마크·링크 공유 지원)"""
    try:
        inv_map = {v: k for k, v in MENU_NAMES.items()}
        mkey = inv_map.get(active_menu_label, "1")
        desired = {"menu": mkey}
        if mkey == "2" and st.session_state.get("m2_reg"):
            desired["reg"] = st.session_state["m2_reg"]
        elif mkey == "3" and st.session_state.get("m3_active"):
            act = st.session_state["m3_active"]
            desired["reg"] = act["reg"]
            desired["date"] = act["date"]
        elif mkey == "4" and st.session_state.get("m4_active"):
            act = st.session_state["m4_active"]
            desired["reg"] = act["reg"]
            desired["art"] = normalize_article_query(act["ref"])
        elif mkey == "5" and st.session_state.get("m5_active"):
            act = st.session_state["m5_active"]
            desired["reg"] = act["reg"]
            desired["date"] = act["date"]
            desired["art"] = normalize_article_query(act["ref"])
        elif mkey == "6" and st.session_state.get("m6_active"):
            act = st.session_state["m6_active"]
            desired["kw"] = act["keyword"]
            if act.get("target") and act["target"] != "전체 규정 (All)":
                desired["reg"] = act["target"]
        elif mkey == "7" and st.session_state.get("m7_active"):
            act = st.session_state["m7_active"]
            desired["reg"] = act["reg"]
            desired["art"] = normalize_article_query(act["art"])
        elif mkey == "8" and st.session_state.get("m8_active"):
            act = st.session_state["m8_active"]
            desired["kw"] = act["kw"]

        current = {k: str(v) for k, v in st.query_params.items()}
        desired_str = {k: str(v) for k, v in desired.items() if v}
        if current != desired_str:
            st.query_params.clear()
            for k, v in desired_str.items():
                st.query_params[k] = v
    except Exception:
        pass

def _apply_pending_navigation(reg_names: list):
    """위젯 생성 전 보류 중인 네비게이션 요청을 session_state에 안전하게 반영"""
    pending = st.session_state.pop("_nav_pending", None)
    if not pending:
        return
    mkey = pending.get("menu_key")
    if mkey in MENU_NAMES:
        st.session_state["active_menu"] = MENU_NAMES[mkey]

    reg = pending.get("reg")
    art = pending.get("art")
    date = pending.get("date")
    kw = pending.get("kw")
    auto_run = pending.get("auto_run", True)
    valid_reg = reg if (reg and reg in reg_names) else None

    if mkey == "2" and valid_reg:
        st.session_state["m2_reg"] = valid_reg
    elif mkey == "3" and valid_reg:
        st.session_state["m3_reg"] = valid_reg
        dates = get_regulation_dates(valid_reg)
        chosen_date = date if (date and date in dates) else (dates[0] if dates else None)
        if chosen_date:
            st.session_state["m3_date"] = chosen_date
            if auto_run:
                st.session_state["m3_active"] = {"reg": valid_reg, "date": chosen_date}
                st.session_state["m3_page"] = 1
    elif mkey == "4" and valid_reg:
        st.session_state["m4_reg"] = valid_reg
        if art:
            st.session_state["m4_ref"] = art
            if auto_run:
                st.session_state["m4_active"] = {"reg": valid_reg, "ref": art}
    elif mkey == "5" and valid_reg:
        st.session_state["m5_reg"] = valid_reg
        dates = get_regulation_dates(valid_reg)
        chosen_date = date if (date and date in dates) else (dates[0] if dates else None)
        if chosen_date:
            st.session_state["m5_date"] = chosen_date
        if art:
            st.session_state["m5_ref"] = art
            if auto_run and chosen_date:
                st.session_state["m5_active"] = {"reg": valid_reg, "date": chosen_date, "ref": art}
    elif mkey == "6":
        if valid_reg:
            st.session_state["m6_target"] = valid_reg
        if kw is not None:
            st.session_state["m6_kw"] = kw
            if auto_run and kw.strip():
                st.session_state["m6_active"] = {
                    "target": st.session_state.get("m6_target", "전체 규정 (All)"),
                    "keyword": kw.strip(),
                    "latest": st.session_state.get("m6_latest", True),
                    "scope": st.session_state.get("m6_scope_code", "all"),
                }
                st.session_state["m6_page"] = 1
    elif mkey == "7" and valid_reg:
        st.session_state["m7_reg"] = valid_reg
        if art:
            st.session_state["m7_art"] = art
            if auto_run:
                st.session_state["m7_active"] = {
                    "reg": valid_reg,
                    "art": art,
                    "latest": st.session_state.get("m7_latest", True),
                }
                st.session_state["m7_int_page"] = 1
                st.session_state["m7_part_page"] = 1
                st.session_state["m7_ext_page"] = 1
                st.session_state["m7_preview_idx"] = None
    elif mkey == "8":
        if kw is not None:
            st.session_state["m8_kw"] = kw
            if auto_run and kw.strip():
                default_regs = [
                    r for r in MARKET_COMPARISON_PRESETS["업무규정 비교 (유가·코스닥·코넥스·파생)"]
                    if r in reg_names
                ] or reg_names[:min(3, len(reg_names))]
                cur_regs = [r for r in st.session_state.get("m8_regs", default_regs) if r in reg_names] or default_regs
                st.session_state["m8_regs"] = cur_regs
                st.session_state["m8_active"] = {
                    "regs": tuple(cur_regs),
                    "kw": kw.strip(),
                    "mode": st.session_state.get("m8_mode_code", "title_and_body"),
                    "main_only": st.session_state.get("m8_main_only", True),
                }

def _inject_custom_css():
    """가독성과 다크/라이트 모드 호환성을 높이는 경량 CSS 스타일"""
    st.markdown(
        """
        <style>
        .rule-card-meta { font-size: 0.85rem; opacity: 0.78; margin-bottom: 4px; }
        .rule-range-badge {
            display: inline-block; font-size: 0.75rem; font-weight: 600;
            background-color: rgba(255, 165, 0, 0.18); color: #b45309;
            padding: 1px 7px; border-radius: 10px; margin-left: 6px;
        }
        .rule-addendum-badge {
            display: inline-block; font-size: 0.75rem; font-weight: 600;
            background-color: rgba(99, 102, 241, 0.16); color: #4338ca;
            padding: 1px 7px; border-radius: 10px; margin-left: 6px;
        }
        .rule-title-hit-badge {
            display: inline-block; font-size: 0.73rem; font-weight: 600;
            background-color: rgba(16, 185, 129, 0.16); color: #047857;
            padding: 1px 7px; border-radius: 10px; margin-left: 6px;
        }
        .rule-status-new {
            background-color: #e6ffed; color: #1a7f37;
            padding: 10px 14px; border-radius: 8px; border: 1px solid #aceebb; line-height: 1.65;
        }
        .rule-status-del {
            background-color: #ffeef0; color: #cf222e;
            padding: 10px 14px; border-radius: 8px; border: 1px solid #ffcecb;
            text-decoration: line-through; line-height: 1.65;
        }
        .rule-side-old {
            background-color: #fff8f8; color: #1f2328;
            padding: 10px 12px; border-radius: 8px; border: 1px solid #f3c6c6; line-height: 1.65; font-size: 0.93rem;
        }
        .rule-side-new {
            background-color: #f6fff8; color: #1f2328;
            padding: 10px 12px; border-radius: 8px; border: 1px solid #b7ebc6; line-height: 1.65; font-size: 0.93rem;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

def _render_pagination(total_items: int, page_size: int, state_key: str):
    """재사용 가능한 페이지네이션 컨트롤 (start_idx, end_idx 반환)"""
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    cur_page = st.session_state.get(state_key, 1)
    if cur_page < 1 or cur_page > total_pages:
        cur_page = 1
        st.session_state[state_key] = 1

    if total_pages > 1:
        p1, p2, p3 = st.columns([1, 2, 1])
        with p1:
            if st.button("◀ 이전 페이지", key=f"{state_key}_prev", disabled=(cur_page <= 1), width="stretch"):
                st.session_state[state_key] = cur_page - 1
                st.rerun()
        with p2:
            st.markdown(
                f"<div style='text-align:center; padding-top:6px;'>"
                f"<strong>{cur_page} / {total_pages} 페이지</strong> (총 {total_items:,}건 중 {(cur_page - 1) * page_size + 1}~{min(cur_page * page_size, total_items)}건)"
                f"</div>",
                unsafe_allow_html=True,
            )
        with p3:
            if st.button("다음 페이지 ▶", key=f"{state_key}_next", disabled=(cur_page >= total_pages), width="stretch"):
                st.session_state[state_key] = cur_page + 1
                st.rerun()

    start_idx = (cur_page - 1) * page_size
    end_idx = min(start_idx + page_size, total_items)
    return start_idx, end_idx

def _render_sidebar(db_stats: dict, reg_names: list):
    """좌측 사이드바: DB 연결 현황 · 메뉴 선택 · 빠른 조항 점프 · 최근 조회 기록 · 참고 자료 관리"""
    with st.sidebar:
        st.subheader("🗄️ 데이터베이스 연결 현황")
        if is_postgres():
            st.success("🟢 **온라인 DB (Supabase PostgreSQL)**")
            conn_host = DB_DIAGNOSTICS.get("connected_host") or "Supabase Cloud"
            st.caption(f"✅ 클라우드 연결됨 (`{conn_host}`) — 업로드/변경 시 데이터가 영구 보존됩니다.")
        else:
            if DB_DIAGNOSTICS.get("supabase_configured"):
                st.error("🔴 **Supabase 연결 불가 (로컬 SQLite 대체 작동 중)**")
                err_msg = DB_DIAGNOSTICS.get("error_message") or "원인 미상"
                project_ref = DB_DIAGNOSTICS.get("project_ref")

                st.warning(f"⚠️ **실패 사유**: {err_msg}")

                with st.expander("🛠️ 해결 방법 (프로젝트 복원 안내)", expanded=True):
                    if project_ref:
                        dashboard_url = f"https://supabase.com/dashboard/project/{project_ref}"
                        st.markdown(
                            f"1. **Supabase 프로젝트 일시정지 확인**:\n"
                            f"   Supabase 무료 티어는 7일간 접속이 없으면 자동으로 인스턴스가 일시정지(Paused)됩니다.\n\n"
                            f"2. 👉 **[Supabase 프로젝트 복원 바로가기]({dashboard_url})**\n"
                            f"   대시보드에서 **[Restore project]** 버튼을 클릭하시면 1~2분 내로 활성화됩니다.\n\n"
                            f"3. 활성화 후 아래 버튼을 클릭하면 즉시 온라인 모드로 재연결됩니다."
                        )
                    else:
                        st.markdown(
                            "1. Supabase 대시보드에서 프로젝트 상태를 확인해주세요.\n\n"
                            "2. `.streamlit/secrets.toml`의 `SUPABASE_DB_URL` 정보를 확인해주세요."
                        )

                    if st.button("🔄 Supabase 다시 연결", type="primary", width="stretch"):
                        _resolve_db_engine_cached.clear()
                        _connect_postgres_cached.clear()
                        ensure_db_initialized.clear()
                        clear_db_cache()
                        st.rerun()
                st.caption("ℹ️ 현재는 로컬 DB(`regulation_master.db`)를 읽어 정상 검색이 가능합니다. (새로 추가한 데이터는 로컬에만 반영됨)")
            else:
                st.warning("📁 **로컬 DB (SQLite)**")
                st.caption("⚠️ SUPABASE_DB_URL이 설정되지 않아 로컬 SQLite 모드로 동작합니다. 영구 저장을 위해 Secrets에 URL을 등록해주세요.")

        sqlite_mb = get_sqlite_file_size()
        st.caption(f"📊 실데이터: **{db_stats['reg_count']}개 규정** / **{db_stats['row_count']:,}건 조항**")
        if sqlite_mb > 0:
            st.caption(f"💾 로컬 백업 DB: **{sqlite_mb} MB**")
        st.markdown("---")

        # =====================================================
        # 기능 선택 (최상단 바로 아래 — 접근성 최우선)
        # =====================================================
        st.header("🔍 기능 선택")
        if "active_menu" not in st.session_state:
            st.session_state["active_menu"] = MENU_NAMES["1"]
        menu = st.radio("메뉴 선택", list(MENU_NAMES.values()), key="active_menu")

        # =====================================================
        # ⚡ 빠른 조항 점프 커맨드 바 (축약어 즉시 이동)
        # =====================================================
        if reg_names:
            st.markdown("---")
            st.caption("⚡ **빠른 조항 점프** (`유가 업무 20-2`, `코스닥 상장 28`, `25`)")
            with st.form("sidebar_quick_jump_form", border=False):
                qj_cmd = st.text_input(
                    "빠른 조항 점프",
                    placeholder="예: 유가 업무 20-2",
                    label_visibility="collapsed",
                    key="sidebar_qj_cmd",
                )
                qc1, qc2 = st.columns(2)
                with qc1:
                    qj_go_m7 = st.form_submit_button("🔗 역참조", width="stretch")
                with qc2:
                    qj_go_m4 = st.form_submit_button("🕰️ 이력", width="stretch")

            if (qj_go_m7 or qj_go_m4) and qj_cmd and qj_cmd.strip():
                fallback_r = (
                    st.session_state.get("m7_reg")
                    or st.session_state.get("m4_reg")
                    or (PREFERRED_REG_NAME if PREFERRED_REG_NAME in reg_names else reg_names[0])
                )
                p_reg, p_art = parse_quick_jump_command(qj_cmd, reg_names, fallback_reg=fallback_r)
                if p_reg and p_art:
                    dest_m = "7" if qj_go_m7 else "4"
                    _record_recent_view(p_reg, p_art, dest_m)
                    _navigate_to(dest_m, reg=p_reg, art=p_art, auto_run=True)
                else:
                    st.warning("규정/조항 번호를 확인해주세요. (예: `유가 업무 20-2`)")

        # =====================================================
        # 최근 조회 기록 (원클릭 복귀)
        # =====================================================
        recent_views = st.session_state.get("recent_views", [])
        if recent_views:
            st.markdown("---")
            st.caption("🕒 **최근 조회 조항 (클릭하여 이동)**")
            for idx, rv in enumerate(recent_views):
                icon = "🕰️" if rv["menu_key"] == "4" else ("🔎" if rv["menu_key"] == "5" else "🔗")
                short_r = rv["reg"].replace("유가증권시장 ", "유가 ").replace("코스닥시장 ", "코스닥 ").replace(" 시행세칙", " 세칙")
                if st.button(f"{icon} {short_r} {rv['art']}", key=f"recent_jump_{idx}", width="stretch"):
                    _navigate_to(rv["menu_key"], reg=rv["reg"], art=rv["art"], auto_run=True)

        st.markdown("---")

        # =====================================================
        # 참고 자료 관리 메뉴 (접기 가능) — 원본 파일 보관 및 DB 적재
        # =====================================================
        with st.expander("📁 참고 자료 관리 (업로드 · 동기화 · 백업)", expanded=False):
            st.caption("ℹ️ '규정' 폴더의 파일들은 원본 참고 자료 및 백업용입니다. 시스템의 모든 검색과 목록은 DB 실데이터를 기준으로 실시간 동작합니다.")

            # --- (0) rule.krx.co.kr 직접 파싱 · 과거 연혁 자동 동기화 ---
            if HAS_KRX_CRAWLER:
                st.markdown("**(0) 🌐 rule.krx.co.kr 직접 파싱 · 과거 연혁 동기화**")
                st.caption(
                    "HWP 수동 다운로드 없이 KRX 법무포털 HTML·표·과거 전체 연혁(2005~현재)을 직접 파싱해 DB에 적재합니다. "
                    "(해외 IP 차단으로 한국 IP 로컬 `./run.sh` 실행 시에만 동작하며, 웹(Streamlit Cloud) 이용 시에는 로컬 `./sync.sh` 또는 아래 파일 업로드를 사용하세요.)"
                )
                krx_scope_label = st.selectbox(
                    "수집 대상",
                    [
                        "특정 규정 선택 (권장 · 전체 연혁)",
                        "핵심 시장규정 24개 (최신 개정본 동기화)",
                        "KRX 공개 업무규정 전체 (~90개 · 최신본)",
                        "KRX 공개 규정 전체 (94개 · 최신본)",
                    ],
                    key="sb_krx_scope",
                )
                sb_selected_regs = None
                sb_scope = "core"
                sb_hist_mode = "latest"
                sb_max_rev = None

                if krx_scope_label.startswith("특정 규정"):
                    if st.button("📋 포털 전체 규정 목록 불러오기 (~100개)", key="sb_krx_load_cat"):
                        with st.spinner("rule.krx.co.kr 규정 목록을 조회 중입니다..."):
                            try:
                                st.session_state["sb_krx_catalog"] = get_krx_catalog_live(public_only=True)
                            except Exception as exc:
                                st.error(f"❌ KRX 규정 목록 조회 오류: {exc}")
                    cat_list = st.session_state.get("sb_krx_catalog") or []
                    reg_choices = [c["regulation_name"] for c in cat_list] if cat_list else list(CORE_MARKET_REGULATIONS)
                    sb_selected_regs = st.multiselect(
                        "동기화할 규정 선택",
                        reg_choices,
                        default=[PREFERRED_REG_NAME] if PREFERRED_REG_NAME in reg_choices else reg_choices[:1],
                        key="sb_krx_reg_multi",
                    )
                    sb_depth = st.radio(
                        "연혁 수집 깊이",
                        ["과거 전체 연혁 (2005~현재)", "최근 15개 연혁", "최신 1개만"],
                        horizontal=False,
                        key="sb_krx_depth",
                    )
                    sb_hist_mode = "latest" if sb_depth == "최신 1개만" else "all"
                    sb_max_rev = 15 if sb_depth == "최근 15개 연혁" else None
                elif krx_scope_label.startswith("핵심 시장규정"):
                    sb_scope = "core"
                    sb_hist_mode = "latest"
                elif krx_scope_label.startswith("KRX 공개 규정 전체"):
                    sb_scope = "all"
                    sb_hist_mode = "latest"
                else:
                    sb_scope = "market"
                    sb_hist_mode = "latest"

                sb_upgrade_hwp = st.checkbox(
                    "기존 HWP 적재 일자도 웹 HTML·표 파싱본으로 업그레이드",
                    value=False,
                    key="sb_krx_upgrade",
                )

                if st.button("🌐 rule.krx.co.kr 직접 파싱 실행", type="primary", key="sb_krx_run_btn"):
                    if krx_scope_label.startswith("특정 규정") and not sb_selected_regs:
                        st.warning("최소 1개 이상의 규정을 선택해주세요.")
                    else:
                        pbar = st.progress(0.0)
                        sbox = st.empty()

                        def _sb_cb(ev: dict):
                            sbox.caption(f"⏳ {ev.get('message', '')}")
                            if ev.get("phase") == "sync_revision" and ev.get("rev_total"):
                                base = (ev.get("reg_idx", 1) - 1) / max(1, ev.get("reg_total", 1))
                                part = (ev.get("rev_idx", 0) / max(1, ev.get("rev_total", 1))) / max(1, ev.get("reg_total", 1))
                                pbar.progress(min(1.0, base + part))
                            elif ev.get("phase") == "discover" and ev.get("reg_total"):
                                pbar.progress(min(1.0, (ev.get("reg_idx", 1) - 1) / max(1, ev.get("reg_total", 1))))

                        try:
                            if is_postgres():
                                krx_res = sync_krx_regulations(
                                    pg_conn_factory=get_connection,
                                    scope=sb_scope,
                                    reg_names=sb_selected_regs,
                                    history_mode=sb_hist_mode,
                                    max_revisions=sb_max_rev,
                                    upgrade_existing=sb_upgrade_hwp,
                                    progress_cb=_sb_cb,
                                )
                            else:
                                krx_res = sync_krx_regulations(
                                    sqlite_path=DB_FILE,
                                    scope=sb_scope,
                                    reg_names=sb_selected_regs,
                                    history_mode=sb_hist_mode,
                                    max_revisions=sb_max_rev,
                                    upgrade_existing=sb_upgrade_hwp,
                                    progress_cb=_sb_cb,
                                )
                            pbar.empty()
                            sbox.empty()
                            clear_db_cache()
                            ins_n = krx_res["pg_inserted"] if is_postgres() else krx_res["sqlite_inserted"]
                            upd_n = krx_res["pg_updated"] if is_postgres() else krx_res["sqlite_updated"]
                            skp_n = krx_res["pg_skipped"] if is_postgres() else krx_res["sqlite_skipped"]
                            rows_n = krx_res["pg_rows"] if is_postgres() else krx_res["sqlite_rows"]
                            st.success(
                                f"✅ 완료 ({krx_res['elapsed_sec']}초) — 신규 {ins_n}건 · 갱신 {upd_n}건 · "
                                f"건너뜀 {skp_n}건 ({rows_n:,}조항, 표 {krx_res['tables_extracted']}개)"
                            )
                            if krx_res.get("pg_quota_stopped"):
                                st.warning(f"⚠️ Supabase 용량 안전 상한({krx_res['pg_size_mb']} MB) 도달로 추가 적재를 안전 중단했습니다.")
                            if krx_res.get("errors"):
                                st.warning(f"오류 {len(krx_res['errors'])}건: {krx_res['errors'][0]}")
                            if ins_n > 0 or upd_n > 0:
                                st.button("🔄 최신 데이터 즉시 반영", on_click=st.rerun, key="sb_krx_rerun")
                        except Exception as exc:
                            pbar.empty()
                            sbox.empty()
                            st.error(f"❌ KRX 직접 파싱 오류: {exc}")

                st.markdown("---")

            # --- (1) 파일 업로드 → 자동 DB 등록 (원스톱) ---
            st.markdown("**(1) 신규 파일 업로드 → DB 자동 등록**")

            if is_postgres():
                st.info("💡 **Supabase 클라우드 저장**: 업로드 시 파싱된 모든 조항이 클라우드 DB에 즉시 적재되어 영구 보존됩니다.")
            else:
                st.warning("⚠️ **주의**: 현재 로컬 SQLite 모드입니다. Streamlit Cloud에서는 재부팅 시 데이터가 소실되므로 `SUPABASE_DB_URL`을 설정하세요.")

            if st.checkbox("📋 파일명 가이드라인 보기 (필독)"):
                st.markdown(
                    f"""
                    업로드 시 파일명에서 **규정명**과 **개정일자**를 자동으로 추출하여 DB에 적재합니다.
                    (파일명에 `_전문_`이 포함되어 있어도 DB에는 순수 규정명으로 정규화되어 저장됩니다.)

                    **권장 형식**
                    ```
                    {FILENAME_GUIDE}
                    ```
                    **예시**
                    ```
                    {FILENAME_EXAMPLE}
                    ```
                    - `YYYYMMDD` : 개정일자 8자리 숫자 (예: `20240315`) — **필수**
                    - `_전문_` : 규정명과 일자를 구분 (권장)
                    - `.hwp`, `.txt`, `.csv` 파일 형식 모두 지원
                    """
                )

            overwrite_opt = st.checkbox("🔄 기존 동일 개정일자 존재 시 덮어쓰기", value=False)
            uploaded_files = st.file_uploader(
                "규정 파일 업로드 (.hwp, .txt, .csv / 복수 가능)",
                type=["hwp", "txt", "csv"],
                accept_multiple_files=True,
                help=f"권장 형식: {FILENAME_GUIDE}",
            )

            if st.button("🚀 업로드 파일 자동 처리 및 DB 적재", type="primary"):
                if not uploaded_files:
                    st.warning("먼저 업로드할 파일을 선택해주세요.")
                else:
                    ins = upd = skip = errs = 0
                    progress_bar = st.progress(0)
                    for i, uf in enumerate(uploaded_files):
                        with st.spinner(f"처리 중: {uf.name}"):
                            res = process_uploaded_file(uf, overwrite=overwrite_opt)
                        status = res.get("status")
                        if status == "inserted":
                            ins += 1
                            st.success(f"✅ [{res['reg_name']}] {res['reg_date']} 등록 완료 ({res.get('rows', 0)}건)")
                        elif status == "updated":
                            upd += 1
                            st.success(f"🔄 [{res['reg_name']}] {res['reg_date']} 덮어쓰기 완료 ({res.get('rows', 0)}건)")
                        elif status == "skipped":
                            skip += 1
                            st.info(f"⏭️ [{res['reg_name']}] {res['reg_date']} — 이미 등록되어 건너뜀")
                        else:
                            errs += 1
                            st.error(f"❌ {res['filename']} — {res.get('message', '알 수 없는 오류')}")
                        progress_bar.progress((i + 1) / len(uploaded_files))
                    progress_bar.empty()
                    st.success(f"처리 완료! (신규: {ins} / 갱신: {upd} / 건너뜀: {skip} / 오류: {errs})")
                    if ins > 0 or upd > 0:
                        st.button("🔄 최신 데이터 즉시 반영 (새로고침)", on_click=st.rerun)

            recent_df = get_recent_uploads(5)
            if not recent_df.empty:
                with st.expander("📋 최근 업로드 이력 (DB 영구 기록)"):
                    st.dataframe(recent_df, hide_index=True, width="stretch")

            st.markdown("---")

            # --- (2) 규정 폴더 HWP 자동 검사 및 DB 적재 ---
            st.markdown("**(2) 규정 폴더 HWP 자동 검사 및 DB 적재**")
            if st.button("🔄 미등록 HWP 검사 및 자동 적재"):
                with st.spinner("규정 폴더 내 HWP 파일을 스캔하여 미등록 규정을 동기화 중입니다..."):
                    ins, err, items = auto_sync_missing_hwps()
                    if ins > 0:
                        st.success(f"✅ 총 {ins}건의 규정 개정본이 DB에 자동 등록되었습니다!")
                        for item in items:
                            st.write(f"- **{item[0]}** ({item[1]}): {item[2]:,}건 조항")
                        st.rerun()
                    elif err > 0:
                        st.error(f"동기화 중 오류가 {err}건 발생했습니다.")
                    else:
                        st.info("ℹ️ 모든 HWP 파일이 이미 DB에 등록되어 있습니다.")

            st.markdown("---")

            # --- (3) 개별 수동 도구 ---
            st.markdown("**(3) 개별 수동 도구 (단계별 변환)**")
            if st.button("📄 HWP -> TXT 변환"):
                if not HAS_PYHWP:
                    st.error("pyhwp 라이브러리가 설치되어 있지 않습니다. 'pip install pyhwp'를 실행해주세요.")
                else:
                    with st.spinner("HWP 파일을 파싱하여 TXT로 변환 중입니다..."):
                        conv, skip, err, msg = convert_hwp_to_txt_st()
                        if conv == -1:
                            st.warning(msg)
                        elif conv == 0 and skip == 0:
                            st.info(msg)
                        else:
                            st.success(f"HWP->TXT 변환 완료! (신규: {conv}개, 건너뜀: {skip}개, 오류: {err}개)")

            if st.button("📄 TXT -> CSV 변환"):
                with st.spinner("TXT 파일을 파싱하여 CSV로 변환 중입니다..."):
                    conv, skip, err, msg = convert_txt_files_to_csv()
                    if conv == -1:
                        st.warning(msg)
                    elif conv == 0 and skip == 0:
                        st.info(msg)
                    else:
                        st.success(f"TXT->CSV 변환 완료! (신규: {conv}개, 건너뜀: {skip}개, 오류: {err}개)")

            if st.button("📄 CSV 파일 ➜ DB 수동 적재"):
                with st.spinner(f"'{DATA_DIR}' 폴더 내 CSV 파일 스캔 및 DB 적재 중..."):
                    cnt, skip = load_files()
                if cnt == -1:
                    st.warning(f"폴더가 생성되었습니다. CSV 파일을 '{DATA_DIR}'에 넣어주세요.")
                else:
                    st.success(f"DB 동기화 완료! (신규: {cnt}개, 건너뜀: {skip}개)")

            st.markdown("---")

            # --- (4) DB 특정 개정본 삭제 ---
            st.markdown("**(4) DB 특정 개정본 삭제 관리**")
            reg_names_for_del = get_regulation_names()
            if reg_names_for_del:
                del_reg_name = st.selectbox("삭제 대상 규정 선택", reg_names_for_del, key="del_reg_select")
                del_dates = get_regulation_dates(del_reg_name)
                if del_dates:
                    del_reg_date = st.selectbox("삭제 대상 개정일자 선택", del_dates, key="del_date_select")
                    target_count = get_clause_count(del_reg_name, del_reg_date)
                    st.warning(f"선택 항목: **[{del_reg_name}] {del_reg_date}** (총 {target_count:,}건 조항)")

                    del_files_opt = st.checkbox(
                        "로컬 참고 파일(.hwp, .txt, .csv)도 함께 삭제",
                        value=False,
                        key="del_files_checkbox",
                    )
                    del_confirm = st.checkbox(
                        f"⚠️ [{del_reg_name}] ({del_reg_date}) DB 삭제에 동의합니다.",
                        key="del_confirm_checkbox",
                    )
                    if st.button("🗑️ 선택한 개정본 DB에서 삭제", type="secondary", disabled=not del_confirm):
                        with st.spinner("DB에서 삭제 중입니다..."):
                            del_res = delete_regulation_revision(del_reg_name, del_reg_date, delete_local_files=del_files_opt)
                        if del_res.get("status") == "success":
                            msg = f"✅ [{del_res['reg_name']}] {del_res['reg_date']} {del_res['deleted_rows']:,}건 삭제 완료."
                            if del_res["deleted_files"]:
                                msg += f" (로컬 파일 {len(del_res['deleted_files'])}개 삭제)"
                            st.success(msg)
                            st.rerun()
                        else:
                            st.error(f"삭제 실패: {del_res.get('message', '알 수 없는 오류')}")
                else:
                    st.info("해당 규정에 등록된 개정일자가 없습니다.")
            else:
                st.info("DB에 등록된 규정이 없습니다.")

            st.markdown("---")

            # --- (5) 로컬 DB 최적화 (VACUUM) ---
            st.markdown("**(5) 로컬 SQLite DB 최적화 (VACUUM)**")
            st.caption(f"현재 로컬 DB 크기: **{sqlite_mb} MB**")
            if st.button("🧹 로컬 DB 압축 최적화"):
                with st.spinner("SQLite VACUUM 및 ANALYZE 실행 중..."):
                    opt_res = optimize_sqlite_db()
                if opt_res.get("status") == "success":
                    st.success(f"✅ {opt_res['before_mb']} MB ➜ **{opt_res['after_mb']} MB** (절감: {opt_res['saved_mb']} MB)")
                    st.rerun()
                else:
                    st.error(f"최적화 실패: {opt_res.get('message')}")

            st.markdown("---")

            # --- (6) 데이터 백업 및 내보내기 ---
            st.markdown("**(6) 데이터 백업 및 내보내기**")
            if st.button("📥 DB 전체 엑셀 다운로드 준비"):
                if is_postgres() or os.path.exists(DB_FILE):
                    with st.spinner("엑셀 파일 생성 중... (데이터 양에 따라 수 초~수십 초 소요될 수 있습니다)"):
                        try:
                            excel_data = export_db_to_excel(raise_on_error=True)
                        except Exception as exc:
                            st.error(f"엑셀 백업 생성 중 오류가 발생했습니다: {exc}")
                        else:
                            if excel_data:
                                st.download_button(
                                    label="💾 전체 백업 엑셀 다운로드",
                                    data=excel_data,
                                    file_name="regulation_db_dump.xlsx",
                                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                )
                            else:
                                st.error("엑셀 백업 생성 중 오류가 발생했습니다.")
                else:
                    st.warning("백업할 데이터베이스가 없습니다.")

    return menu

# =========================================================
# 6. 메뉴별 렌더링 함수 (Menu 1 ~ Menu 8)
# =========================================================

def _render_side_by_side_diff(old_txt: str, new_txt: str, old_label: str = "개정 전", new_label: str = "개정 후"):
    """좌우 2단 신구대조표 뷰 렌더링"""
    c_l, c_r = st.columns(2)
    with c_l:
        st.caption(f"📕 **{old_label}**")
        st.markdown(
            f"<div class='rule-side-old'>{html.escape(repair_hwp_garbled_text(old_txt or ''))}</div>",
            unsafe_allow_html=True,
        )
    with c_r:
        st.caption(f"📗 **{new_label} (변경점 강조)**")
        diff_html = generate_inline_diff_html(old_txt, new_txt)
        st.markdown(f"<div class='rule-side-new'>{diff_html}</div>", unsafe_allow_html=True)

def _render_menu1(reg_names: list):
    st.subheader("📂 시스템 DB 등록 규정 목록 (실시간 실데이터)")
    st.caption("※ 실제 데이터베이스(DB)에 적재된 전체 규정 및 개정본 현황을 실시간 집계합니다.")
    df_summary = get_menu1_summary()
    if df_summary.empty:
        st.info("데이터베이스에 등록된 규정 데이터가 없습니다. 사이드바의 '참고 자료 관리'에서 파일을 등록해주세요.")
        return

    m1, m2, m3 = st.columns(3)
    m1.metric("📚 등록 규정 수", f"{len(df_summary):,}개")
    m2.metric("📅 총 개정본 수", f"{int(df_summary['개정본 수'].sum()):,}개")
    m3.metric("📄 총 등록 조항 수", f"{int(df_summary['총 조항(레코드) 수'].sum()):,}건")

    st.dataframe(df_summary, width="stretch", hide_index=True)

    st.markdown("---")
    st.markdown("##### ⚡ 선택한 규정 바로 열기")
    c1, c2, c3, c4 = st.columns([2.8, 1.1, 1.1, 1.1], vertical_alignment="bottom")
    with c1:
        default_idx = reg_names.index(PREFERRED_REG_NAME) if PREFERRED_REG_NAME in reg_names else 0
        quick_reg = st.selectbox("규정 선택", reg_names, index=default_idx, key="m1_quick_reg")
    with c2:
        if st.button("📖 최신 전문 보기", type="primary", width="stretch", key="m1_go_m3"):
            _navigate_to("3", reg=quick_reg, auto_run=True)
    with c3:
        if st.button("⚖️ 개정 신구대조", width="stretch", key="m1_go_m2"):
            _navigate_to("2", reg=quick_reg, auto_run=False)
    with c4:
        if st.button("🌐 시장 간 비교", width="stretch", key="m1_go_m8"):
            _navigate_to("8", kw="유동성공급", auto_run=True)

def _render_menu2(reg_names: list, default_reg_index: int):
    st.subheader("📅 규정별 개정 히스토리 및 개정일 간 신구대조표")
    st.caption("※ 선택한 규정의 개정본 목록을 확인하고, **두 개정일 사이의 전체 변경 조항 신구대조표**를 자동 생성합니다.")
    if not reg_names:
        st.info("데이터가 없습니다.")
        return

    if "m2_reg" not in st.session_state or st.session_state["m2_reg"] not in reg_names:
        st.session_state["m2_reg"] = reg_names[default_reg_index]
    target = st.selectbox("규정 선택", reg_names, key="m2_reg")
    _render_krx_history_sync_panel(target, key_prefix="m2")
    df_dates = get_menu2_history(target)
    dates = df_dates["개정일자"].tolist() if not df_dates.empty else []

    tab_list, tab_diff = st.tabs([
        f"📅 개정일자 목록 ({len(dates)}개)",
        "⚖️ 두 개정일 간 전체 신구대조표 비교",
    ])

    with tab_list:
        st.write(f"**{target}** 개정일 목록 (DB 실데이터 기준 총 **{len(df_dates)}개** 개정본):")
        st.dataframe(df_dates, width="stretch", hide_index=True)
        if dates:
            c1, c2 = st.columns([3, 1], vertical_alignment="bottom")
            with c1:
                open_d = st.selectbox("전문 조회할 개정일자", dates, key="m2_open_date")
            with c2:
                if st.button("📖 해당 버전 전문 보기", type="primary", width="stretch", key="m2_open_btn"):
                    _navigate_to("3", reg=target, date=open_d, auto_run=True)

    with tab_diff:
        if len(dates) < 2:
            st.info("신구대조표를 비교하려면 해당 규정에 최소 2개 이상의 개정본이 등록되어 있어야 합니다.")
            return

        c1, c2, c3 = st.columns([2, 2, 1], vertical_alignment="bottom")
        with c1:
            old_date = st.selectbox("이전 개정일 (구법)", dates, index=min(1, len(dates) - 1), key=f"m2_old_{target}")
        with c2:
            new_date = st.selectbox("비교 개정일 (신법)", dates, index=0, key=f"m2_new_{target}")
        with c3:
            run_diff = st.button("⚖️ 비교 실행", type="primary", width="stretch", key="m2_run_diff")

        oc1, oc2, oc3 = st.columns([1.4, 1.8, 1.8], vertical_alignment="center")
        with oc1:
            inc_addendum = st.checkbox("📎 부칙·서식 포함 비교", value=False, key="m2_inc_add")
        with oc2:
            ign_rev_tags = st.checkbox("🏷️ 단순 연혁부기(<개정...>) 변경 제외", value=False, key="m2_ign_rev")
        with oc3:
            m2_view_mode = st.radio(
                "표시 형식",
                ["인라인 통합 Diff", "좌우 2단 대조"],
                horizontal=True,
                label_visibility="collapsed",
                key="m2_view_mode",
            )

        if run_diff:
            if old_date == new_date:
                st.warning("서로 다른 두 개정일자를 선택해주세요.")
            else:
                st.session_state["m2_diff_active"] = {"reg": target, "old": old_date, "new": new_date}
                st.session_state["m2_diff_page"] = 1

        active = st.session_state.get("m2_diff_active")
        if active and active["reg"] == target and active["old"] != active["new"]:
            with st.spinner("두 개정본의 전체 조문을 비교하여 신구대조표를 생성 중입니다..."):
                diff_res = get_revision_diff(
                    active["reg"],
                    active["old"],
                    active["new"],
                    include_addendum=inc_addendum,
                    ignore_revision_tags=ign_rev_tags,
                )

            counts = diff_res["counts"]
            all_items = diff_res["items"]

            scope_note = "본칙+부칙" if inc_addendum else "본칙 기준"
            st.markdown(
                f"#### 📊 **[{active['reg']}]** `{format_date_kr(active['old'])}` ➜ `{format_date_kr(active['new'])}` 개정 요약 ({scope_note})"
            )
            mc1, mc2, mc3, mc4 = st.columns(4)
            mc1.metric("🆕 신설", f"{counts['신설']:,}건")
            mc2.metric("✏️ 변경", f"{counts['변경']:,}건")
            mc3.metric("🗑️ 삭제", f"{counts['삭제']:,}건")
            mc4.metric("─ 유지 (동일)", f"{counts['유지']:,}건")

            if not all_items:
                st.info("두 개정본 사이에 실질적인 조문 내용 변경이 없습니다. (단순 띄어쓰기·마침표 차이 자동 무시)")
                return

            f1, f2, f3 = st.columns([2, 2, 1.5], vertical_alignment="bottom")
            with f1:
                sel_statuses = st.multiselect(
                    "변경 유형 필터",
                    ["신설", "변경", "삭제"],
                    default=["신설", "변경", "삭제"],
                    key="m2_diff_statuses",
                )
            with f2:
                diff_kw = st.text_input("결과 내 조항/키워드 필터", placeholder="예: 제20조의2 또는 공매도", key="m2_diff_kw")
            with f3:
                excel_diff = export_revision_diff_to_excel(all_items, active["reg"], active["old"], active["new"])
                safe_r = active["reg"].replace(" ", "_")
                st.download_button(
                    label="📥 신구대조표 엑셀(.xlsx)",
                    data=excel_diff,
                    file_name=f"신구대조표_{safe_r}_{active['old']}_{active['new']}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    width="stretch",
                )

            filtered_items = [x for x in all_items if x["status"] in sel_statuses]
            if diff_kw and diff_kw.strip():
                kw_l = diff_kw.strip()
                filtered_items = [
                    x for x in filtered_items
                    if kw_l in x["label"] or kw_l in x["title"] or kw_l in x["old_content"] or kw_l in x["new_content"]
                ]

            st.caption(f"표시 대상: **{len(filtered_items):,}건** (전체 변경 {len(all_items):,}건 중)")
            s_idx, e_idx = _render_pagination(len(filtered_items), 25, "m2_diff_page")

            for idx, item in enumerate(filtered_items[s_idx:e_idx], start=s_idx):
                status = item["status"]
                badge_map = {"신설": ("🆕 신설", "blue"), "변경": ("✏️ 변경", "orange"), "삭제": ("🗑️ 삭제", "red")}
                b_txt, b_col = badge_map[status]
                title_part = f" ({item['title']})" if item["title"] else ""
                with st.container(border=True):
                    hc1, hc2, hc3 = st.columns([6, 1.2, 1.2])
                    with hc1:
                        st.markdown(f":{b_col}[**{b_txt}**] **📌 {item['label']}{title_part}**")
                    with hc2:
                        if st.button("🕰️ 이력", key=f"m2d_h_{idx}", width="stretch"):
                            _navigate_to("4", reg=active["reg"], art=extract_base_article(item["ref_no"]), auto_run=True)
                    with hc3:
                        if st.button("🔗 역참조", key=f"m2d_r_{idx}", width="stretch"):
                            _navigate_to("7", reg=active["reg"], art=extract_base_article(item["ref_no"]), auto_run=True)

                    if status == "변경":
                        if m2_view_mode == "좌우 2단 대조":
                            _render_side_by_side_diff(
                                item["old_content"],
                                item["new_content"],
                                old_label=f"구법 ({format_date_kr(active['old'])})",
                                new_label=f"신법 ({format_date_kr(active['new'])})",
                            )
                        else:
                            diff_html = generate_inline_diff_html(item["old_content"], item["new_content"])
                            st.markdown(render_diff_box_html(diff_html), unsafe_allow_html=True)
                    elif status == "신설":
                        st.markdown(f"<div class='rule-status-new'>{html.escape(item['new_content'])}</div>", unsafe_allow_html=True)
                    else:
                        st.markdown(f"<div class='rule-status-del'>{html.escape(item['old_content'])}</div>", unsafe_allow_html=True)

def _render_menu3(reg_names: list, default_reg_index: int):
    st.subheader("📖 규정 전문 조회")
    st.caption("선택한 규정 및 개정일자의 전체 조문을 본칙·부칙 구분, 조항 목차 바로가기, 리더 뷰/테이블 뷰로 조회합니다.")
    if not reg_names:
        st.info("데이터베이스에 등록된 규정 데이터가 없습니다.")
        return

    if "m3_reg" not in st.session_state or st.session_state["m3_reg"] not in reg_names:
        st.session_state["m3_reg"] = reg_names[default_reg_index]

    c1, c2, c3 = st.columns([2.5, 1.5, 1], vertical_alignment="bottom")
    with c1:
        target = st.selectbox("규정", reg_names, key="m3_reg")
    dates = get_regulation_dates(target)
    if dates and st.session_state.get("m3_date") not in dates:
        st.session_state["m3_date"] = dates[0]
    with c2:
        date = st.selectbox("날짜", dates, key="m3_date") if dates else st.selectbox("날짜", [], key="m3_date_empty")
    with c3:
        if st.button("조회", type="primary", width="stretch", key="m3_query_btn") and date:
            st.session_state["m3_active"] = {"reg": target, "date": date}
            st.session_state["m3_page"] = 1
            st.session_state["m3_toc_jump"] = "전체 조항 보기"

    active = st.session_state.get("m3_active")
    if not active:
        return

    a_reg, a_date = active["reg"], active["date"]
    df = get_menu3_full_text(a_reg, a_date)
    if df.empty:
        st.warning("해당 일자의 조문 데이터가 없습니다.")
        return

    # rule.krx.co.kr 직접 파싱으로 추출된 구조화 HTML 표가 있는 경우 선택 열람 지원
    krx_tbl_df = get_krx_tables_for_revision(a_reg, a_date)
    if not krx_tbl_df.empty:
        with st.expander(f"📊 원문 HTML 구조화 표 보기 ({len(krx_tbl_df)}건)", expanded=False):
            for _, tr in krx_tbl_df.iterrows():
                sec_lbl = "부칙" if int(tr.get("is_addendum") or 0) == 1 else "본칙"
                st.markdown(f"**[{sec_lbl} · {tr['ref_no']}] 표 #{int(tr['table_index'])}**")
                st.markdown(tr["markdown"])
                st.markdown("---")

    # 본칙/부칙 필터 및 조항 목차 점프 바
    nav1, nav2 = st.columns([1.6, 2.4], vertical_alignment="bottom")
    with nav1:
        sec_flt = st.radio(
            "본칙/부칙 구분",
            ["전체", "본칙만", "부칙·서식만"],
            horizontal=True,
            key="m3_sec_flt",
        )
    filtered_df = df
    if sec_flt == "본칙만":
        filtered_df = filtered_df[~filtered_df["is_addendum"]].reset_index(drop=True)
    elif sec_flt == "부칙·서식만":
        filtered_df = filtered_df[filtered_df["is_addendum"]].reset_index(drop=True)

    toc_options = ["전체 조항 보기"]
    seen_toc = set()
    toc_map = {}
    for _, r in filtered_df.iterrows():
        b_art = extract_base_article(str(r["조항"]))
        is_add = bool(r["is_addendum"])
        t_key = (is_add, b_art)
        if b_art and t_key not in seen_toc:
            seen_toc.add(t_key)
            prefix_tag = "[부칙] " if is_add else ""
            t_lbl = f"{prefix_tag}{b_art} ({r['조명']})" if r["조명"] else f"{prefix_tag}{b_art}"
            if t_lbl not in toc_map:
                toc_options.append(t_lbl)
                toc_map[t_lbl] = t_key

    with nav2:
        if st.session_state.get("m3_toc_jump") not in toc_options:
            st.session_state["m3_toc_jump"] = "전체 조항 보기"
        sel_toc = st.selectbox("📑 조항 목차 바로가기", toc_options, key="m3_toc_jump")

    if sel_toc != "전체 조항 보기" and sel_toc in toc_map:
        want_add, want_art = toc_map[sel_toc]
        filtered_df = filtered_df[
            (filtered_df["is_addendum"] == want_add)
            & (filtered_df["조항"].map(extract_base_article) == want_art)
        ].reset_index(drop=True)

    # 전문 내 즉석 검색 필터 + 다운로드
    fc1, fc2, fc3 = st.columns([2.5, 1.25, 1.25], vertical_alignment="bottom")
    with fc1:
        in_filter = st.text_input(
            "🔎 전문 내 빠른 필터 (조항 번호 또는 키워드)",
            placeholder="예: 제20조의2 또는 공매도 (입력 즉시 필터링)",
            key="m3_in_filter",
        )
    filter_terms = []
    if in_filter and in_filter.strip():
        kw_s = in_filter.strip()
        filter_terms = get_hang_variants(kw_s) or [kw_s]
        mask = filtered_df.apply(
            lambda r: any(t in str(r["조항"]) or t in str(r["조명"]) or t in str(r["내용"]) for t in filter_terms),
            axis=1,
        )
        filtered_df = filtered_df[mask].reset_index(drop=True)

    export_df = filtered_df.drop(columns=["is_addendum"], errors="ignore")
    with fc2:
        excel_bytes = export_dataframe_to_excel(export_df, sheet_name=a_reg[:30])
        st.download_button(
            label=f"📥 엑셀(.xlsx) ({len(export_df):,}건)",
            data=excel_bytes,
            file_name=f"{a_reg}_{a_date}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )
    with fc3:
        full_txt = "\n\n".join(
            [f"[{'부칙 ' if r['is_addendum'] else ''}{r['조항']}] {r['조명']}\n{r['내용']}" for _, r in filtered_df.iterrows()]
        )
        st.download_button(
            label="📥 텍스트(.txt)",
            data=full_txt.encode("utf-8-sig"),
            file_name=f"{a_reg}_{a_date}.txt",
            mime="text/plain",
            width="stretch",
        )

    main_cnt = int((~df["is_addendum"]).sum())
    add_cnt = int(df["is_addendum"].sum())
    st.success(
        f"**[{a_reg}] {format_date_kr(a_date)}** — 표시 **{len(filtered_df):,}건** "
        f"(전체 {len(df):,}건: 본칙 {main_cnt:,}건 · 부칙/서식 {add_cnt:,}건)"
    )

    tab_reader, tab_table = st.tabs(["📄 문서 리더 뷰 (가독성)", "📊 테이블 뷰"])
    with tab_reader:
        if filtered_df.empty:
            st.warning("필터 조건과 일치하는 조항이 없습니다.")
        else:
            s_idx, e_idx = _render_pagination(len(filtered_df), 30, "m3_page")
            for idx, row in filtered_df.iloc[s_idx:e_idx].iterrows():
                title_part = f" ({row['조명']})" if row["조명"] else ""
                add_badge = " <span class='rule-addendum-badge'>부칙</span>" if row["is_addendum"] else ""
                with st.container(border=True):
                    rc1, rc2, rc3 = st.columns([6, 1.1, 1.1])
                    with rc1:
                        st.markdown(f"**📌 {row['조항']}{title_part}**{add_badge}", unsafe_allow_html=True)
                    with rc2:
                        if st.button("🕰️ 이력", key=f"m3_h_{idx}", width="stretch"):
                            _navigate_to("4", reg=a_reg, art=extract_base_article(row["조항"]), auto_run=True)
                    with rc3:
                        if st.button("🔗 역참조", key=f"m3_r_{idx}", width="stretch"):
                            target_ref = to_arabic_hang(normalize_article_query(str(row["조항"]))) or extract_base_article(row["조항"])
                            _navigate_to("7", reg=a_reg, art=target_ref, auto_run=True)
                    body_md = highlight_terms(str(row["내용"]), filter_terms, "red") if filter_terms else str(row["내용"])
                    st.markdown(body_md)
    with tab_table:
        st.dataframe(export_df, width="stretch", height=620, hide_index=True)

def _render_menu4(reg_names: list, default_reg_index: int):
    st.subheader("🕰️ 조항 변경 이력 추적")
    st.caption("조항 번호를 입력하여 역대 개정 이력과 신구대조표(인라인 Diff 또는 좌우 2단 대조)를 조회합니다. (`20-2`, `2조22항` 등 축약 입력 지원)")
    if not reg_names:
        st.info("데이터베이스에 등록된 규정 데이터가 없습니다.")
        return

    if "m4_reg" not in st.session_state or st.session_state["m4_reg"] not in reg_names:
        st.session_state["m4_reg"] = reg_names[default_reg_index]
    if "m4_ref" not in st.session_state:
        st.session_state["m4_ref"] = DEFAULT_ART_NO

    with st.form("history_form", border=False):
        c1, c2 = st.columns(2)
        with c1:
            target = st.selectbox("규정", reg_names, key="m4_reg")
        with c2:
            ref = st.text_input("조항 번호", key="m4_ref", placeholder="예: 제20조의2, 20-2, 제2조제22항, 제25조")
        search_btn = st.form_submit_button("히스토리 검색", type="primary")

    _render_krx_history_sync_panel(target, key_prefix="m4")

    if search_btn and ref and ref.strip():
        st.session_state["m4_active"] = {"reg": target, "ref": ref.strip()}
        _record_recent_view(target, normalize_article_query(ref.strip()), "4")

    active = st.session_state.get("m4_active")
    if not active:
        return

    a_reg, a_ref = active["reg"], active["ref"]
    norm_ref = normalize_article_query(a_ref)
    df = get_menu4_history(a_reg, norm_ref)
    if df.empty:
        st.warning(f"**[{a_reg}]**에서 '{norm_ref}' 조항의 이력 결과가 없습니다. (입력값: `{a_ref}`)")
        return

    # 상단 액션 바 및 필터
    ac1, ac2, ac3 = st.columns([2.4, 1.3, 1.3], vertical_alignment="center")
    with ac1:
        changes_only = st.checkbox(
            "✏️ 실제 변경·신설·삭제 시점만 모아보기 (유지 숨김)",
            value=True,
            key="m4_changes_only",
        )
    with ac2:
        if st.button("🔗 이 조항 역참조 분석", width="stretch", key="m4_jump_m7"):
            _navigate_to("7", reg=a_reg, art=norm_ref, auto_run=True)
    with ac3:
        export_df = df.copy()
        export_df["구분"] = export_df["is_addendum"].map(lambda x: "부칙" if x else "본칙")
        export_cols = [c for c in ["reg_date", "구분", "ref_no", "article_title", "content"] if c in export_df.columns]
        excel_m4 = export_dataframe_to_excel(
            export_df[export_cols].rename(columns={"reg_date": "개정일자", "ref_no": "조항", "article_title": "조명", "content": "내용"}),
            sheet_name=f"{norm_ref}_이력",
        )
        st.download_button(
            label="📥 변경 이력 엑셀(.xlsx)",
            data=excel_m4,
            file_name=f"변경이력_{a_reg.replace(' ', '_')}_{norm_ref}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )

    op1, op2, op3 = st.columns([1.4, 1.8, 1.8], vertical_alignment="center")
    with op1:
        main_only_m4 = st.checkbox("📘 본칙 조항만 보기", value=False, key="m4_main_only")
    with op2:
        ignore_rev_tags = st.checkbox("🏷️ 연혁부기(<개정...>)만 바뀐 버전 숨김", value=False, key="m4_ign_rev")
    with op3:
        m4_view_mode = st.radio(
            "비교 방식",
            ["인라인 통합 Diff", "좌우 2단 대조"],
            horizontal=True,
            label_visibility="collapsed",
            key="m4_view_mode",
        )

    work_df = df[~df["is_addendum"]] if main_only_m4 else df
    if work_df.empty:
        st.info("본칙에 해당하는 조항 이력이 없습니다. ('본칙 조항만 보기' 해제 시 부칙 조항을 확인할 수 있습니다)")
        return

    grouped_keys = sorted(
        work_df.groupby(["occ_idx", "ref_no"]).groups.keys(),
        key=lambda k: (k[0], natural_ref_sort_key(k[1])),
    )

    for occ_idx, r_no in grouped_keys:
        group = work_df[(work_df["occ_idx"] == occ_idx) & (work_df["ref_no"] == r_no)].sort_values("reg_date")
        latest_title = ""
        for t in reversed(group["article_title"].tolist()):
            if t and t != "삭제":
                latest_title = t
                break
        if not latest_title:
            for t in reversed(group["article_title"].tolist()):
                if t:
                    latest_title = t
                    break

        timeline = []
        prev = None
        prev_del = False
        change_cnt = 0
        for _, row in group.iterrows():
            content = row["content"] or ""
            t_cur = row["article_title"] or ""
            curr_del = is_deleted_clause(t_cur, content)
            if prev is None:
                badge, color = ("🗑️ 삭제", "red") if curr_del else ("🆕 신설", "blue")
            elif not prev_del and curr_del:
                badge, color = "🗑️ 삭제", "red"
                change_cnt += 1
            elif prev_del and not curr_del:
                badge, color = "🆕 신설 (부활)", "blue"
                change_cnt += 1
            elif prev_del and curr_del:
                badge, color = "─ 유지", "grey"
            elif is_substantive_change(prev, content, ignore_revision_tags=ignore_rev_tags):
                badge, color = "✏️ 변경", "orange"
                change_cnt += 1
            else:
                badge, color = "─ 유지", "grey"
            timeline.append((row["reg_date"], badge, color, prev, content))
            prev = content
            prev_del = curr_del

        addendum_tag = f" [부칙{'' if occ_idx == 1 else f' #{occ_idx}'}]" if occ_idx > 0 else ""
        title_str = f" ({latest_title})" if latest_title else ""
        summary_hint = f"총 {len(timeline)}개 버전 · 실질 변경 {change_cnt}회"

        with st.expander(f"📌 {r_no}{addendum_tag}{title_str}  —  {summary_hint}", expanded=(occ_idx == 0)):
            milestones = [f"{b.split()[0]} {format_date_kr(d)}" for d, b, _, _, _ in timeline if b != "─ 유지"]
            st.caption("📍 **개정 연혁**: " + (" → ".join(milestones) if milestones else "변경 없음"))

            rendered_any = False
            prev_date_str = ""
            for reg_d, badge, color, prev_txt, curr_txt in timeline:
                if changes_only and badge == "─ 유지":
                    prev_date_str = reg_d
                    continue
                rendered_any = True
                st.markdown(f":{color}[**[{format_date_kr(reg_d)}] {badge}**]")
                if badge == "✏️ 변경":
                    if m4_view_mode == "좌우 2단 대조":
                        _render_side_by_side_diff(
                            prev_txt,
                            curr_txt,
                            old_label=f"직전 버전 ({format_date_kr(prev_date_str)})" if prev_date_str else "개정 전",
                            new_label=f"개정 버전 ({format_date_kr(reg_d)})",
                        )
                    else:
                        diff_html = generate_inline_diff_html(prev_txt, curr_txt)
                        st.markdown(render_diff_box_html(diff_html), unsafe_allow_html=True)
                        with st.expander("📄 개정 후 원문 전문 보기", expanded=False):
                            st.caption(curr_txt)
                elif badge.startswith("🆕"):
                    st.markdown(f"> {curr_txt}")
                elif badge == "🗑️ 삭제":
                    if prev_txt:
                        st.markdown(f"<div class='rule-status-del'>{html.escape(prev_txt)}</div>", unsafe_allow_html=True)
                    st.caption(curr_txt)
                else:
                    st.caption(curr_txt)
                prev_date_str = reg_d
                st.divider()
            if not rendered_any:
                st.caption("표시할 변경 내역이 없습니다.")

def _render_menu5(reg_names: list, default_reg_index: int):
    st.subheader("🔎 특정 시점 조항 상세 조회")
    st.caption("특정 규정의 지정 일자 버전에 수록된 조항의 상세 내용을 본칙과 부칙으로 정확히 구분하여 조회합니다.")
    if not reg_names:
        st.info("데이터베이스에 등록된 규정 데이터가 없습니다.")
        return

    if "m5_reg" not in st.session_state or st.session_state["m5_reg"] not in reg_names:
        st.session_state["m5_reg"] = reg_names[default_reg_index]
    if "m5_ref" not in st.session_state:
        st.session_state["m5_ref"] = DEFAULT_ART_NO

    c1, c2 = st.columns(2)
    with c1:
        target = st.selectbox("규정", reg_names, key="m5_reg")
    dates = get_regulation_dates(target)
    if dates and st.session_state.get("m5_date") not in dates:
        st.session_state["m5_date"] = dates[0]
    with c2:
        date = st.selectbox("날짜", dates, key="m5_date") if dates else st.selectbox("날짜", [], key="m5_date_empty")

    with st.form("detail_form", border=False):
        c3, c4 = st.columns([4, 1], vertical_alignment="bottom")
        with c3:
            ref = st.text_input("조항 번호", key="m5_ref", placeholder="예: 제20조의2, 20-2, 제2조제22항, 제25조")
        with c4:
            search_btn = st.form_submit_button("조회", type="primary", width="stretch")

    if search_btn and ref and ref.strip() and date:
        st.session_state["m5_active"] = {"reg": target, "date": date, "ref": ref.strip()}
        _record_recent_view(target, normalize_article_query(ref.strip()), "5")

    active = st.session_state.get("m5_active")
    if not active:
        return

    a_reg, a_date, a_ref = active["reg"], active["date"], active["ref"]
    norm_ref = normalize_article_query(a_ref)
    df = get_menu5_detail(a_reg, a_date, norm_ref)
    if df.empty:
        st.warning(f"**[{a_reg} / {format_date_kr(a_date)}]**에서 '{norm_ref}' 조항을 찾을 수 없습니다. (입력값: `{a_ref}`)")
        return

    export_df = df.drop(columns=["is_addendum"], errors="ignore")
    main_df = df[~df["is_addendum"]]
    add_df = df[df["is_addendum"]]

    ac1, ac2, ac3, ac4 = st.columns([2.0, 1.1, 1.1, 1.2], vertical_alignment="center")
    with ac1:
        st.success(f"**[{a_reg}] {norm_ref}** ({format_date_kr(a_date)}) — 본칙 {len(main_df)}건" + (f" · 부칙 {len(add_df)}건" if not add_df.empty else ""))
    with ac2:
        if st.button("🕰️ 변경 이력", width="stretch", key="m5_go_m4"):
            _navigate_to("4", reg=a_reg, art=norm_ref, auto_run=True)
    with ac3:
        if st.button("🔗 역참조 분석", width="stretch", key="m5_go_m7"):
            _navigate_to("7", reg=a_reg, art=norm_ref, auto_run=True)
    with ac4:
        st.download_button(
            label="📥 엑셀 다운로드",
            data=export_dataframe_to_excel(export_df, sheet_name=norm_ref[:30]),
            file_name=f"{a_reg.replace(' ', '_')}_{a_date}_{norm_ref}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )

    tab_card, tab_tbl, tab_copy = st.tabs(["📄 법령 카드 뷰", "📊 테이블 뷰", "📋 원문 복사"])
    with tab_card:
        for _, row in main_df.iterrows():
            title_s = f" ({row['조명']})" if row["조명"] else ""
            with st.container(border=True):
                st.markdown(f"**📌 {row['조항']}{title_s}**")
                st.markdown(f"> {row['내용']}")
        if not add_df.empty:
            with st.expander(f"📎 동일 조항 번호의 부칙·서식 조문 ({len(add_df)}건)", expanded=main_df.empty):
                for _, row in add_df.iterrows():
                    title_s = f" ({row['조명']})" if row["조명"] else ""
                    with st.container(border=True):
                        st.markdown(f"**📌 {row['조항']}{title_s}** <span class='rule-addendum-badge'>부칙</span>", unsafe_allow_html=True)
                        st.markdown(f"> {row['내용']}")
    with tab_tbl:
        st.dataframe(export_df, width="stretch", hide_index=True)
    with tab_copy:
        plain_txt = "\n\n".join(
            [f"[{'부칙 ' if r['is_addendum'] else ''}{r['조항']}] {r['조명']}\n{r['내용']}" for _, r in df.iterrows()]
        )
        st.code(plain_txt, language=None)

def _render_menu6(reg_names: list):
    st.subheader("🔍 통합 키워드 검색")
    st.caption("💡 **복합 검색 연산자 지원**: 공백(AND) · `|` (OR) · `-` (NOT 제외)  |  검색 범위(전체·조명·조항번호) 및 본칙 전용 필터를 지원합니다.")
    if not reg_names:
        st.info("데이터베이스에 등록된 규정 데이터가 없습니다.")
        return

    st.caption("⚡ **자주 쓰는 실무 키워드 (원클릭 검색)**")
    chip_cols = st.columns(len(QUICK_KEYWORDS))
    for i, qkw in enumerate(QUICK_KEYWORDS):
        with chip_cols[i]:
            if st.button(qkw, key=f"m6_chip_{i}", width="stretch"):
                _navigate_to("6", kw=qkw, auto_run=True)

    scope_labels = {
        "본문 + 조명 + 조항번호 (전체)": "all",
        "조명(조항 제목)만": "title",
        "조항번호만": "ref_no",
    }
    target_options = ["전체 규정 (All)"] + reg_names
    if "m6_target" not in st.session_state or st.session_state["m6_target"] not in target_options:
        st.session_state["m6_target"] = "전체 규정 (All)"
    if "m6_latest" not in st.session_state:
        st.session_state["m6_latest"] = True
    if "m6_kw" not in st.session_state:
        st.session_state["m6_kw"] = ""

    with st.form("keyword_search_form", border=False):
        c1, c2 = st.columns([1.2, 2])
        with c1:
            target = st.selectbox("대상 규정", target_options, key="m6_target")
            scope_lbl = st.selectbox("검색 범위", list(scope_labels.keys()), key="m6_scope_lbl")
            latest = st.checkbox("최신 규정만", key="m6_latest")
        with c2:
            keyword = st.text_input("검색어", key="m6_kw", placeholder="예: 공매도 호가 / 거래정지 | 중단 / 정리매매 -세칙")
            btn = st.form_submit_button("검색", type="primary")

    if btn:
        if keyword and keyword.strip():
            sel_scope = scope_labels.get(scope_lbl, "all")
            st.session_state["m6_scope_code"] = sel_scope
            st.session_state["m6_active"] = {
                "target": target,
                "keyword": keyword.strip(),
                "latest": latest,
                "scope": sel_scope,
            }
            st.session_state["m6_page"] = 1
            st.session_state["m6_reg_filter"] = "전체 보기"
        else:
            st.warning("검색어를 입력해주세요.")

    active = st.session_state.get("m6_active")
    if not active:
        return

    a_target = active["target"]
    a_kw = active["keyword"]
    a_latest = active["latest"]
    a_scope = active.get("scope", "all")

    raw_df = get_menu6_keyword_search(a_target, a_kw, a_latest, search_scope=a_scope)
    if raw_df.empty:
        st.warning(f"'{a_kw}'에 대한 검색 결과가 없습니다.")
        return

    main_only_m6 = st.checkbox("📘 본칙 조항만 보기 (부칙·서식 검색결과 제외)", value=False, key="m6_main_only")
    df = raw_df[~raw_df["is_addendum"]].reset_index(drop=True) if main_only_m6 else raw_df
    if df.empty:
        st.info("본칙에 해당하는 검색 결과가 없습니다. ('본칙 조항만 보기' 해제 시 부칙 결과를 확인할 수 있습니다)")
        return

    reg_counts = df["regulation_name"].value_counts()
    st.success(f"검색어 **`{a_kw}`** — 총 **{len(df):,}건** 검색됨 ({len(reg_counts)}개 규정)")

    export_df = df.drop(columns=["is_addendum"], errors="ignore")
    col_dl1, col_dl2, col_flt = st.columns([1.2, 1.2, 2], vertical_alignment="bottom")
    safe_kw = re.sub(r'[^\w가-힣]', '_', a_kw)[:30]
    with col_dl1:
        excel_bytes = export_dataframe_to_excel(export_df, sheet_name="통합키워드검색")
        st.download_button(
            label=f"📥 전체 엑셀(.xlsx) ({len(export_df):,}건)",
            data=excel_bytes,
            file_name=f"검색결과_{safe_kw}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )
    with col_dl2:
        csv_bytes = export_df.to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            label="📥 전체 CSV 다운로드",
            data=csv_bytes,
            file_name=f"검색결과_{safe_kw}.csv",
            mime="text/csv",
            width="stretch",
        )
    with col_flt:
        filter_opts = ["전체 보기"] + [f"{r} ({cnt}건)" for r, cnt in reg_counts.items()]
        if st.session_state.get("m6_reg_filter") not in filter_opts:
            st.session_state["m6_reg_filter"] = "전체 보기"
        sel_reg_flt = st.selectbox("규정별 결과 필터", filter_opts, key="m6_reg_filter")

    display_df = df
    if sel_reg_flt != "전체 보기":
        chosen_r = sel_reg_flt.rsplit(" (", 1)[0]
        display_df = df[df["regulation_name"] == chosen_r].reset_index(drop=True)

    or_groups, _ = parse_search_query(a_kw)
    kw_variants = []
    for grp in or_groups:
        for term in grp:
            kw_variants.extend(get_hang_variants(term) or [term])
    if not kw_variants:
        kw_variants = get_hang_variants(a_kw)

    s_idx, e_idx = _render_pagination(len(display_df), 30, "m6_page")
    for idx, row in display_df.iloc[s_idx:e_idx].iterrows():
        add_badge = " <span class='rule-addendum-badge'>부칙</span>" if row["is_addendum"] else ""
        with st.container(border=True):
            hc1, hc2, hc3 = st.columns([6, 1.1, 1.1])
            with hc1:
                hl_title = highlight_terms(str(row["article_title"] or ""), kw_variants, "red")
                st.markdown(
                    f"**📌 [{row['regulation_name']}] {row['ref_no']} {hl_title}** "
                    f":grey[[{format_date_kr(row['reg_date'])}]]{add_badge}",
                    unsafe_allow_html=True,
                )
            with hc2:
                if st.button("🕰️ 이력", key=f"m6_h_{idx}", width="stretch"):
                    _navigate_to("4", reg=row["regulation_name"], art=extract_base_article(row["ref_no"]), auto_run=True)
            with hc3:
                if st.button("🔗 역참조", key=f"m6_r_{idx}", width="stretch"):
                    _navigate_to("7", reg=row["regulation_name"], art=extract_base_article(row["ref_no"]), auto_run=True)
            st.markdown(highlight_terms(str(row["content"] or ""), kw_variants, "red"))

def _render_citation_cards(items: list, color: str, show_reg_name: bool, key_prefix: str, filter_kw: str = ""):
    """메뉴 7 역참조 결과 카드 리스트 렌더링 (부칙 배지 · 범위인용 배지 · 페이지네이션 · 원클릭 연계)"""
    filtered = items
    if filter_kw and filter_kw.strip():
        fk = filter_kw.strip()
        filtered = [
            it for it in items
            if fk in str(it["row"].get("content", ""))
            or fk in str(it["row"].get("ref_no", ""))
            or fk in str(it["row"].get("article_title", ""))
            or fk in str(it["row"].get("regulation_name", ""))
        ]

    if not filtered:
        st.caption("해당하는 인용 결과가 없습니다.")
        return

    s_idx, e_idx = _render_pagination(len(filtered), 30, f"{key_prefix}_page")
    for idx, item in enumerate(filtered[s_idx:e_idx], start=s_idx):
        row = item["row"]
        spans = item["spans"]
        is_range = item.get("is_range", False)
        is_add = item.get("is_addendum", False)
        reg_prefix = f"[{row['regulation_name']}] " if show_reg_name else ""
        range_badge = " <span class='rule-range-badge'>범위 인용</span>" if is_range else ""
        add_badge = " <span class='rule-addendum-badge'>부칙</span>" if is_add else ""
        with st.container(border=True):
            hc1, hc2, hc3 = st.columns([6, 1.1, 1.1])
            with hc1:
                st.markdown(
                    f"**📌 {reg_prefix}{row['ref_no']} {row['article_title'] or ''}** "
                    f":grey[[시행일자: {format_date_kr(row['reg_date'])}]]{range_badge}{add_badge}",
                    unsafe_allow_html=True,
                )
            with hc2:
                if st.button("🕰️ 이력", key=f"{key_prefix}_h_{idx}", width="stretch"):
                    _navigate_to("4", reg=row["regulation_name"], art=extract_base_article(row["ref_no"]), auto_run=True)
            with hc3:
                if st.button("🔗 역참조", key=f"{key_prefix}_r_{idx}", width="stretch"):
                    _navigate_to("7", reg=row["regulation_name"], art=extract_base_article(row["ref_no"]), auto_run=True)
            st.markdown(highlight_spans(row["content"], spans, color))

def _render_menu7(reg_names: list, default_reg_index: int):
    st.subheader("🔗 조항 인용 및 역참조 분석")
    st.caption(
        "특정 조항의 **역참조(내부·파트너·타 규정에서 인용하는 내역)**와 **정방향 참조(본 조항이 인용 중인 타 조항)**를 정밀 분석합니다. "
        "가지조항 경계 보호, 연속 열거(`규정 제6조, 제25조`), 대명사 복원(`같은 조 제2항`), 범위 인용(`제23조 내지 제25조`)을 모두 지원합니다."
    )
    if not reg_names:
        st.info("데이터베이스에 등록된 규정 데이터가 없습니다.")
        return

    if "m7_reg" not in st.session_state or st.session_state["m7_reg"] not in reg_names:
        st.session_state["m7_reg"] = reg_names[default_reg_index]
    if "m7_art" not in st.session_state:
        st.session_state["m7_art"] = DEFAULT_ART_NO
    if "m7_latest" not in st.session_state:
        st.session_state["m7_latest"] = True

    with st.form("ref_analysis_form", border=False):
        col1, col2 = st.columns(2)
        with col1:
            target_reg = st.selectbox("관심 규정", reg_names, key="m7_reg")
        with col2:
            target_art = st.text_input("관심 조항 번호", key="m7_art", placeholder="예: 제20조의2, 20-2, 제25조, 제26조제1항제2호")
        latest_only = st.checkbox("최신 규정 내용에서만 찾기 (권장)", key="m7_latest")
        search_btn = st.form_submit_button("인용 분석 시작", type="primary")

    if search_btn and target_art and target_art.strip():
        st.session_state["m7_active"] = {
            "reg": target_reg,
            "art": target_art.strip(),
            "latest": latest_only,
        }
        st.session_state["m7_int_page"] = 1
        st.session_state["m7_part_page"] = 1
        st.session_state["m7_ext_page"] = 1
        st.session_state["m7_preview_idx"] = None
        _record_recent_view(target_reg, normalize_article_query(target_art.strip()), "7")

    active = st.session_state.get("m7_active")
    if not active:
        return

    a_reg, a_art, a_latest = active["reg"], active["art"], active["latest"]

    # 1. 관심 조항 원문 조회 (본칙 우선 정방향 인용 추출)
    clean_art, df_target = get_target_article_content(a_reg, a_art, a_latest)
    outgoing_list = []
    if not df_target.empty:
        main_for_out = df_target[df_target["occ_idx"] == 0]
        src_df = main_for_out if not main_for_out.empty else df_target
        combined_text = "\n".join(src_df["content"].fillna("").tolist())
        outgoing_list = extract_outgoing_citations(combined_text, curr_reg=a_reg, all_reg_names=reg_names)

    # 2. 역참조 분석 실행 (캐시)
    analysis = get_menu7_reference_analysis(a_reg, clean_art, a_latest)
    partner_reg_name = analysis["partner_reg_name"]
    raw_internal = analysis["internal"]
    raw_partner = analysis["partner"]
    raw_external = analysis["external"]

    # 관심 조항 원문 박스
    st.markdown(f"### 📖 [관심 조항 원문] {a_reg} {clean_art}")
    if not df_target.empty:
        main_rows = df_target[df_target["occ_idx"] == 0]
        add_rows = df_target[df_target["occ_idx"] > 0]
        first_row = main_rows.iloc[0] if not main_rows.empty else df_target.iloc[0]
        title_suffix = f" ({first_row['article_title']})" if first_row["article_title"] else ""

        with st.container(border=True):
            th1, th2 = st.columns([5.5, 1.5], vertical_alignment="center")
            with th1:
                st.markdown(
                    f"#### 📌 **[{a_reg}] {clean_art}{title_suffix}** "
                    f":grey[[시행일자: {format_date_kr(first_row['reg_date'])}]]"
                )
            with th2:
                if st.button("🕰️ 변경 이력 보기", width="stretch", key="m7_target_hist"):
                    _navigate_to("4", reg=a_reg, art=clean_art, auto_run=True)
            st.markdown("---")
            if not main_rows.empty:
                for _, row in main_rows.iterrows():
                    st.markdown(f"**{row['ref_no']}**")
                    st.markdown(f"> {row['content']}")
            else:
                st.info("해당 조항 번호는 본칙에는 없고 부칙에만 수록되어 있습니다.")
            if not add_rows.empty:
                with st.expander(f"📎 동일 조항 번호의 부칙·서식 조문 ({len(add_rows)}건)", expanded=main_rows.empty):
                    for _, row in add_rows.iterrows():
                        st.markdown(f"**{row['ref_no']}** :grey[({row['article_title'] or '부칙'})]")
                        st.markdown(f"> {row['content']}")
    else:
        st.warning(f"⚠️ 선택하신 규정({a_reg})에서 '{clean_art}' 조항의 원문을 찾을 수 없습니다. (조항 번호를 확인해주세요)")

    st.markdown("---")

    # 본칙 전용 필터 + 상위 범위 확장 버튼 + 요약 메트릭 + 엑셀 다운로드
    st.markdown(f"### 🔗 [{clean_art}] 인용 및 역참조 분석 결과")
    parent_refs = get_parent_clause_refs(clean_art)
    if parent_refs:
        exp_widths = [1.7] + [1.2] * len(parent_refs) + [max(0.5, 5.2 - 1.2 * len(parent_refs))]
        exp_cols = st.columns(exp_widths, vertical_alignment="center")
        with exp_cols[0]:
            st.caption("⬆️ **상위 범위로 넓히기**")
        for p_idx, p_ref in enumerate(parent_refs):
            lbl = f"⬆️ {p_ref} 전체" if p_idx == len(parent_refs) - 1 else f"⬆️ {p_ref}"
            with exp_cols[p_idx + 1]:
                if st.button(lbl, key=f"m7_expand_{p_idx}", width="stretch"):
                    _navigate_to("7", reg=a_reg, art=p_ref, auto_run=True)
    main_only_m7 = st.checkbox("📘 본칙 조항에서의 인용만 보기 (부칙 인용 제외)", value=False, key="m7_main_only")

    results_internal = [x for x in raw_internal if not x.get("is_addendum")] if main_only_m7 else raw_internal
    results_partner = [x for x in raw_partner if not x.get("is_addendum")] if main_only_m7 else raw_partner
    results_external = [x for x in raw_external if not x.get("is_addendum")] if main_only_m7 else raw_external

    if parent_refs and (len(results_internal) + len(results_partner) + len(results_external) == 0):
        st.info(
            f"ℹ️ **{clean_art}**을(를) 직접 지정한 역참조가 없습니다. "
            "상위 포괄 인용(`각 호`, `같은 항` 등)이나 하위 열거·범위 인용(`제1호부터 제4호까지`)을 확인하려면 "
            "위의 **상위 범위로 넓히기** 버튼을 눌러 조회하세요."
        )

    mc1, mc2, mc3, mc4 = st.columns(4)
    mc1.metric("🏠 내부 참조", f"{len(results_internal):,}건")
    mc2.metric(f"🤝 파트너 ({'규정' if '시행세칙' in a_reg else '세칙'})", f"{len(results_partner):,}건")
    mc3.metric("🌏 타 규정 참조", f"{len(results_external):,}건")
    mc4.metric("↗️ 정방향 인용", f"{len(outgoing_list):,}건")

    ac1, ac2 = st.columns([2.5, 1.5], vertical_alignment="bottom")
    with ac1:
        res_filter = st.text_input(
            "🔎 인용 결과 내 키워드 필터",
            placeholder="분석 결과 안에서 특정 키워드나 조항만 추려보기",
            key="m7_res_filter",
        )
    with ac2:
        if not df_target.empty or results_internal or results_partner or results_external or outgoing_list:
            excel_m7_bytes = export_menu7_to_excel(
                df_target=df_target[[c for c in ["reg_date", "ref_no", "article_title", "content"] if c in df_target.columns]] if not df_target.empty else df_target,
                results_internal=results_internal,
                results_partner=results_partner,
                results_external=results_external,
                target_reg=a_reg,
                clean_art=clean_art,
                partner_reg_name=partner_reg_name,
                outgoing_list=outgoing_list,
            )
            st.download_button(
                label="📥 전체 분석 결과 엑셀(.xlsx)",
                data=excel_m7_bytes,
                file_name=f"인용분석_{a_reg.replace(' ', '_')}_{clean_art}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                width="stretch",
                help="관심 조항 원문, 내부/파트너/타규정 역참조, 정방향 인용을 시트별로 분리 저장합니다.",
            )

    tab_int, tab_part, tab_ext, tab_out = st.tabs([
        f"🏠 내부 참조 ({len(results_internal)})",
        f"🤝 {partner_reg_name} ({len(results_partner)})",
        f"🌏 타 규정 참조 ({len(results_external)})",
        f"↗️ 정방향 인용 ({len(outgoing_list)})",
    ])

    with tab_int:
        st.caption(f"**[{a_reg}]** 내부에서 `{clean_art}`을(를) 직접·연속·대명사·범위 인용하는 조항입니다. (타 규정·법령 인용 자동 제외)")
        _render_citation_cards(results_internal, "red", False, "m7_int", res_filter)

    with tab_part:
        st.caption(f"**[{partner_reg_name}]**에서 `{clean_art}`을(를) 지배 접두어 문맥으로 인용하는 조항입니다. (예: `규정 제6조, 제25조` 연속 열거 포함)")
        _render_citation_cards(results_partner, "blue", False, "m7_part", res_filter)

    with tab_ext:
        st.caption(f"제3의 규정에서 **[{a_reg}]**의 `{clean_art}`을(를) 인용하는 조항입니다. (공백 없는 표기 및 동일 시장 내 약칭 포함)")
        _render_citation_cards(results_external, "green", True, "m7_ext", res_filter)

    with tab_out:
        st.caption(f"**[{a_reg} {clean_art}]** 본문 안에서 참조·인용하고 있는 타 규정 및 조항 목록입니다. 화면 이동 없이 원문을 즉시 미리보거나 역참조로 점프할 수 있습니다.")
        if not outgoing_list:
            st.caption("본 조항에서 추출된 정방향 인용 조항이 없습니다.")
        else:
            cur_prev_idx = st.session_state.get("m7_preview_idx")
            for idx, item in enumerate(outgoing_list):
                with st.container(border=True):
                    oc1, oc2, oc3, oc4 = st.columns([4.0, 1.3, 1.3, 1.3], vertical_alignment="center")
                    with oc1:
                        target_hint = f" ➜ **{item['resolved_reg']}**" if item["resolved_reg"] else " *(외부 법령/미등록)*"
                        st.markdown(f"**↗️ `{item['full_label']}`**{target_hint}")
                    with oc2:
                        if item["resolved_reg"]:
                            is_open = (cur_prev_idx == idx)
                            btn_lbl = "🔼 원문 닫기" if is_open else "👁️ 원문 보기"
                            if st.button(btn_lbl, key=f"m7_out_p_{idx}", width="stretch"):
                                st.session_state["m7_preview_idx"] = None if is_open else idx
                                st.rerun()
                    with oc3:
                        if item["resolved_reg"]:
                            if st.button("🔗 역참조", key=f"m7_out_r_{idx}", width="stretch"):
                                _navigate_to("7", reg=item["resolved_reg"], art=item["base_art"], auto_run=True)
                    with oc4:
                        if item["resolved_reg"]:
                            if st.button("🕰️ 이력", key=f"m7_out_h_{idx}", width="stretch"):
                                _navigate_to("4", reg=item["resolved_reg"], art=item["base_art"], auto_run=True)

                    if item["resolved_reg"] and cur_prev_idx == idx:
                        _, prev_df = get_target_article_content(item["resolved_reg"], item["clause"], latest_only=True)
                        prev_main = prev_df[prev_df["occ_idx"] == 0] if not prev_df.empty else prev_df
                        if prev_main.empty and not prev_df.empty:
                            prev_main = prev_df
                        if prev_main.empty:
                            st.caption(f"ℹ️ [{item['resolved_reg']}] 최신본에서 '{item['clause']}' 원문을 찾을 수 없습니다.")
                        else:
                            for _, pr in prev_main.iterrows():
                                pt = f" ({pr['article_title']})" if pr["article_title"] else ""
                                st.markdown(f"🔹 **{pr['ref_no']}{pt}** :grey[[{format_date_kr(pr['reg_date'])}]]")
                                st.markdown(f"> {pr['content']}")

def _render_menu8(reg_names: list):
    st.subheader("🌐 시장 간 규정 비교 (유가증권 · 코스닥 · 코넥스 · 파생상품)")
    st.caption(
        "동일 제도·주제어에 대한 **시장별 최신 규정 조항을 한 화면에서 나란히 비교(Side-by-Side)**하고 병렬 대조표 엑셀로 내보냅니다. "
        "(복합 연산자 공백 AND · `|` OR · `-` NOT 지원)"
    )
    if len(reg_names) < 2:
        st.info("시장 간 비교를 위해서는 최소 2개 이상의 규정이 데이터베이스에 등록되어 있어야 합니다.")
        return

    # 1. 프리셋 그룹 원클릭 선택 버튼
    st.caption("⚡ **규정 비교 그룹 프리셋 (클릭 시 비교 대상 자동 세팅)**")
    preset_names = list(MARKET_COMPARISON_PRESETS.keys())
    p_cols = st.columns(len(preset_names))
    for i, p_name in enumerate(preset_names):
        with p_cols[i]:
            short_lbl = p_name.split(" (")[0]
            if st.button(short_lbl, key=f"m8_preset_{i}", width="stretch"):
                matched = [r for r in MARKET_COMPARISON_PRESETS[p_name] if r in reg_names]
                if matched:
                    st.session_state["m8_regs"] = matched
                    st.rerun()

    # 2. 자주 비교하는 핵심 제도 칩
    st.caption("🏷️ **핵심 제도 빠른 비교 (클릭 시 즉시 대조 실행)**")
    t_cols = st.columns(len(COMPARISON_TOPIC_CHIPS))
    for i, t_kw in enumerate(COMPARISON_TOPIC_CHIPS):
        with t_cols[i]:
            if st.button(t_kw, key=f"m8_topic_{i}", width="stretch"):
                _navigate_to("8", kw=t_kw, auto_run=True)

    default_regs = [
        r for r in MARKET_COMPARISON_PRESETS["업무규정 비교 (유가·코스닥·코넥스·파생)"]
        if r in reg_names
    ] or reg_names[:min(3, len(reg_names))]
    if "m8_regs" not in st.session_state or not st.session_state["m8_regs"]:
        st.session_state["m8_regs"] = default_regs
    else:
        st.session_state["m8_regs"] = [r for r in st.session_state["m8_regs"] if r in reg_names] or default_regs
    if "m8_kw" not in st.session_state:
        st.session_state["m8_kw"] = "유동성공급"

    mode_labels = {
        "조명(제목) 일치 우선 + 본문 포함": "title_and_body",
        "조명(조항 제목)만 엄격 일치": "title_only",
    }

    with st.form("market_comp_form", border=False):
        sel_regs = st.multiselect(
            "비교 대상 규정 선택 (2~4개 권장)",
            reg_names,
            key="m8_regs",
        )
        fc1, fc2, fc3 = st.columns([2.2, 1.5, 1.1], vertical_alignment="bottom")
        with fc1:
            topic_kw = st.text_input(
                "비교할 제도명 / 주제어",
                key="m8_kw",
                placeholder="예: 유동성공급, 공매도, 매매거래정지, 시간외 | 단일가",
            )
        with fc2:
            mode_lbl = st.selectbox("매칭 기준", list(mode_labels.keys()), key="m8_mode_lbl")
        with fc3:
            main_only = st.checkbox("본칙만 비교", value=True, key="m8_main_only")
        comp_btn = st.form_submit_button("🌐 시장 간 비교 실행", type="primary")

    if comp_btn:
        if len(sel_regs) < 2:
            st.warning("비교할 규정을 최소 2개 이상 선택해주세요.")
        elif not topic_kw or not topic_kw.strip():
            st.warning("비교할 제도명 또는 주제어를 입력해주세요.")
        else:
            mode_code = mode_labels.get(mode_lbl, "title_and_body")
            st.session_state["m8_mode_code"] = mode_code
            st.session_state["m8_active"] = {
                "regs": tuple(sel_regs),
                "kw": topic_kw.strip(),
                "mode": mode_code,
                "main_only": main_only,
            }

    active = st.session_state.get("m8_active")
    if not active:
        return

    comp_data = get_menu8_market_comparison(
        selected_regs=tuple(active["regs"]),
        topic_kw=active["kw"],
        search_mode=active.get("mode", "title_and_body"),
        main_only=active.get("main_only", True),
    )
    a_regs = comp_data["selected_regs"]
    latest_dates = comp_data["latest_dates"]
    by_reg = comp_data["by_reg"]
    hl_terms = comp_data["highlight_terms"]

    total_arts = sum(len(by_reg.get(r, [])) for r in a_regs)
    if total_arts == 0:
        st.warning(f"선택한 규정들의 최신본에서 **`{active['kw']}`** 관련 조항이 검색되지 않았습니다.")
        return

    # 시장별 요약 지표 + 엑셀 다운로드
    top1, top2 = st.columns([3.5, 1.3], vertical_alignment="center")
    with top1:
        st.markdown(f"#### 📊 **`{active['kw']}`** 시장별 비교 현황 (총 **{total_arts}개** 조문 매칭)")
    with top2:
        safe_kw = re.sub(r"[^\w가-힣]", "_", active["kw"])[:25]
        excel_m8 = export_market_comparison_to_excel(comp_data, active["kw"])
        st.download_button(
            label="📥 병렬 비교표 엑셀(.xlsx)",
            data=excel_m8,
            file_name=f"시장간비교_{safe_kw}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )

    m_cols = st.columns(min(len(a_regs), 4))
    for i, r_name in enumerate(a_regs):
        groups = by_reg.get(r_name, [])
        c_cnt = sum(len(g["clauses"]) for g in groups)
        short_r = r_name.replace("유가증권시장 ", "유가 ").replace("코스닥시장 ", "코스닥 ").replace("코넥스시장 ", "코넥스 ").replace("파생상품시장 ", "파생 ")
        with m_cols[i % len(m_cols)]:
            st.metric(short_r, f"{len(groups)}개 조 ({c_cnt}항·호)", f"시행 {format_date_kr(latest_dates.get(r_name, '-'))}")

    tab_parallel, tab_flat = st.tabs(["🏛️ 시장별 병렬 대조 뷰 (Side-by-Side)", "📋 통합 조항 목록 테이블"])

    with tab_parallel:
        # 한 행에 최대 4개 규정 컬럼씩 나란히 배치
        chunk_size = min(len(a_regs), 4)
        for start_i in range(0, len(a_regs), chunk_size):
            sub_regs = a_regs[start_i:start_i + chunk_size]
            cols = st.columns(len(sub_regs))
            for col_i, r_name in enumerate(sub_regs):
                groups = by_reg.get(r_name, [])
                r_date = format_date_kr(latest_dates.get(r_name, "-"))
                with cols[col_i]:
                    st.markdown(f"##### 🏛️ {r_name}")
                    st.caption(f"기준 개정일: `{r_date}` · 매칭 **{len(groups)}개 조**")
                    if not groups:
                        st.info("해당 주제어 매칭 조항 없음")
                    for g_idx, g in enumerate(groups):
                        t_part = f" ({highlight_terms(g['title'], hl_terms, 'green')})" if g["title"] else ""
                        hit_badge = " <span class='rule-title-hit-badge'>조명일치</span>" if g["matched_in_title"] else ""
                        add_badge = " <span class='rule-addendum-badge'>부칙</span>" if g["is_addendum"] else ""
                        with st.container(border=True):
                            st.markdown(
                                f"**📌 {g['base_art']}**{t_part}{hit_badge}{add_badge}",
                                unsafe_allow_html=True,
                            )
                            b1, b2 = st.columns(2)
                            with b1:
                                if st.button("🕰️ 이력", key=f"m8_h_{start_i}_{col_i}_{g_idx}", width="stretch"):
                                    _navigate_to("4", reg=r_name, art=g["base_art"], auto_run=True)
                            with b2:
                                if st.button("🔗 역참조", key=f"m8_r_{start_i}_{col_i}_{g_idx}", width="stretch"):
                                    _navigate_to("7", reg=r_name, art=g["base_art"], auto_run=True)

                            clauses = g["clauses"]
                            preview_clauses = clauses[:6]
                            for c in preview_clauses:
                                sub_lbl = c["ref_no"][len(g["base_art"]):] or c["ref_no"]
                                st.markdown(f"**{sub_lbl}** {highlight_terms(c['content'], hl_terms, 'red')}")
                            if len(clauses) > 6:
                                with st.expander(f"➕ 나머지 세부조항 {len(clauses) - 6}건 더 보기", expanded=False):
                                    for c in clauses[6:]:
                                        sub_lbl = c["ref_no"][len(g["base_art"]):] or c["ref_no"]
                                        st.markdown(f"**{sub_lbl}** {highlight_terms(c['content'], hl_terms, 'red')}")

    with tab_flat:
        flat_list = []
        for r_name in a_regs:
            r_date = latest_dates.get(r_name, "-")
            for g in by_reg.get(r_name, []):
                for c in g["clauses"]:
                    flat_list.append({
                        "규정명": r_name,
                        "개정일자": r_date,
                        "구분": "부칙" if g["is_addendum"] else "본칙",
                        "일치유형": "조명 일치" if g["matched_in_title"] else "본문 일치",
                        "조항": c["ref_no"],
                        "조명": g["title"],
                        "내용": c["content"],
                    })
        st.dataframe(pd.DataFrame(flat_list), width="stretch", height=600, hide_index=True)


@st.cache_data(ttl=600)
def get_menu9_verification_report():
    """메뉴 9: 전체 규정 최신본 대상 4대 정적 형식검증 리포트 (캐싱)."""
    if not HAS_RULE_VERIFIER:
        return None
    conn = get_connection()
    try:
        return run_full_verification(conn)
    finally:
        conn.close()


def export_verification_report_to_excel(report: dict) -> bytes:
    """메뉴 9 정적 형식검증 통합 리포트를 다중 시트 엑셀(.xlsx)로 변환."""
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        s = report["summary"]
        sum_df = pd.DataFrame([{"검증 항목": k, "값": v} for k, v in s.items()])
        _write_formatted_sheet(writer, sum_df, "0_검증요약")

        ref_rows = [
            {
                "심각도": i.severity,
                "유형": i.category,
                "출처": "포털 공식링크" if i.evidence == "official_link" else "텍스트 인용",
                "인용 규정": i.source_reg,
                "인용 조항": i.source_ref,
                "대상 규정": i.target_reg,
                "대상 조항": i.target_ref,
                "진단 내용": i.message,
                "본문 발췌": i.snippet,
            }
            for i in report["reference_issues"]
        ]
        _write_formatted_sheet(
            writer,
            pd.DataFrame(ref_rows) if ref_rows else pd.DataFrame([{"안내": "검출된 참조 결함이 없습니다."}]),
            "1_참조무결성",
        )

        pair_df = pd.DataFrame(report["delegation"]["pair_summaries"])
        _write_formatted_sheet(writer, pair_df, "2_위임커버리지")

        unimpl_rows = [
            {
                "상위규정": f.parent_reg,
                "위임 조항": f.parent_ref,
                "조명": f.parent_title,
                "파트너 시행세칙": f.partner_reg,
                "본문 발췌": f.snippet,
            }
            for f in report["delegation"]["findings"]
            if f.status == "UNIMPLEMENTED"
        ]
        _write_formatted_sheet(
            writer,
            pd.DataFrame(unimpl_rows) if unimpl_rows else pd.DataFrame([{"안내": "미수임 위임 조항이 없습니다."}]),
            "3_미수임위임",
        )

        cyc_rows = [
            {
                "심각도": c.severity,
                "유형": c.cycle_type,
                "노드수": c.length,
                "관련 규정": ", ".join(c.regulations),
                "대표 순환 경로": " → ".join(c.path),
                "설명": c.message,
            }
            for c in report["cycles"]
        ]
        _write_formatted_sheet(
            writer,
            pd.DataFrame(cyc_rows) if cyc_rows else pd.DataFrame([{"안내": "순환 참조가 없습니다."}]),
            "4_순환참조SCC",
        )
    return out.getvalue()


def _render_menu9(reg_names: list, default_reg_index: int):
    st.subheader("🛡️ 규정 무결성 정적 검증 (Formal Static Verifier)")
    st.caption(
        "전체 규정 최신본의 본칙 조항과 `rule.krx.co.kr` 공식 링크를 그래프 모델로 구축하여 "
        "**① 깨진·삭제 조문 참조 ② 규정↔세칙 위임 누락 ③ 순환 참조(Tarjan SCC) ④ 개정 연쇄 영향도 ⑤ Lean 4 형식명세**를 정적 검증합니다."
    )
    if not HAS_RULE_VERIFIER:
        st.error("정적 검증 모듈(`modules/rule_verifier.py`)을 로드할 수 없습니다.")
        return
    if not reg_names:
        st.info("검증할 규정 데이터가 없습니다.")
        return

    with st.spinner("전체 규정 참조 그래프를 구축하고 5대 정적 형식검증을 실행 중입니다..."):
        report = get_menu9_verification_report()
    if not report:
        st.warning("검증 리포트를 생성할 수 없습니다.")
        return

    s = report["summary"]
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("검증 규정 / 본칙", f"{s['regulation_count']}개", f"{s['main_clauses_count']:,}조항")
    m2.metric("참조 오류 (ERROR)", f"{s['error_count']}건", f"텍스트 {s['text_error_count']} · 포털 {s['official_link_error_count']}", delta_color="inverse")
    m3.metric("세부 경고 (WARN)", f"{s['warning_count']}건", f"구조 결함 {s['structural_issue_count']}건", delta_color="inverse")
    m4.metric("위임 커버리지", f"{s['delegation_coverage_pct']}%", f"미수임 의심 {s['unimplemented_delegations']}건")
    m5.metric("순환 참조 SCC", f"{s['cycle_scc_count']}개", f"주의 {s['cycle_warning_count']}개")
    m6.metric("구버전 포털링크", f"{s['stale_official_links']:,}건", f"검사 {s['official_links_checked']:,}건")

    dl1, dl2 = st.columns([3, 1], vertical_alignment="center")
    with dl1:
        st.caption(
            f"📌 검사 규모: 활성 조문 **{s['active_articles_count']:,}개** · 삭제 조문 **{s['deleted_articles_count']:,}개** · "
            f"텍스트 인용 **{s['text_edges_count']:,}건** · 포털 공식 링크 **{s['official_links_checked']:,}건**"
        )
    with dl2:
        st.download_button(
            "📥 검증 감사 리포트 (.xlsx)",
            data=export_verification_report_to_excel(report),
            file_name="KRX_규정_정적검증_감사리포트.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )

    tab_ref, tab_del, tab_cyc, tab_imp, tab_lean = st.tabs([
        f"🚨 참조 무결성 ({s['error_count'] + s['warning_count']})",
        f"🤝 규정↔세칙 위임 ({s['delegation_coverage_pct']}%)",
        f"🔄 순환 참조 SCC ({s['cycle_scc_count']})",
        "💥 개정 영향도 시뮬레이터",
        "📐 구조 검증 & Lean 4 명세",
    ])

    # --- Tab 1: 참조 무결성 ---
    with tab_ref:
        fc1, fc2, fc3 = st.columns([1.8, 1.2, 1.2])
        with fc1:
            flt_reg = st.selectbox("규정 필터", ["전체 규정"] + reg_names, key="m9_ref_reg")
        with fc2:
            flt_sev = st.multiselect("심각도", ["ERROR", "WARNING"], default=["ERROR", "WARNING"], key="m9_ref_sev")
        with fc3:
            flt_ev = st.radio("검출 출처", ["전체", "텍스트 인용", "포털 공식링크"], horizontal=True, key="m9_ref_ev")

        filtered_issues = []
        for i in report["reference_issues"]:
            if flt_reg != "전체 규정" and i.source_reg != flt_reg and i.target_reg != flt_reg:
                continue
            if flt_sev and i.severity not in flt_sev:
                continue
            if flt_ev == "텍스트 인용" and i.evidence != "text":
                continue
            if flt_ev == "포털 공식링크" and i.evidence != "official_link":
                continue
            filtered_issues.append(i)

        if not filtered_issues:
            st.success("✅ 선택한 필터 조건에서 참조 무결성 결함이 발견되지 않았습니다.")
        else:
            issue_df = pd.DataFrame([
                {
                    "심각도": "🔴 ERROR" if i.severity == "ERROR" else "🟡 WARN",
                    "결함 유형": i.category,
                    "출처": "포털 공식링크" if i.evidence == "official_link" else "텍스트 인용",
                    "인용 규정": i.source_reg,
                    "인용 조항": i.source_ref,
                    "대상 규정": i.target_reg,
                    "대상 조항": i.target_ref,
                    "진단 내용": i.message,
                }
                for i in filtered_issues
            ])
            st.dataframe(issue_df, width="stretch", hide_index=True, height=380)

            st.markdown("##### 🔍 상위 주요 결함 상세 및 원클릭 점검")
            for idx, i in enumerate(filtered_issues[:15]):
                badge = "🔴 ERROR" if i.severity == "ERROR" else "🟡 WARNING"
                src_badge = "🌐 포털 공식링크" if i.evidence == "official_link" else "📝 텍스트 인용"
                with st.container(border=True):
                    c_txt, c_btn = st.columns([4.2, 1.0], vertical_alignment="center")
                    with c_txt:
                        st.markdown(
                            f"**{badge}** `{i.category}` · {src_badge}  \n"
                            f"**[{i.source_reg}] {i.source_ref}** ➜ **[{i.target_reg}] {i.target_ref}**  \n"
                            f"{i.message}"
                        )
                        if i.snippet:
                            st.caption(f"발췌: {i.snippet}")
                    with c_btn:
                        if st.button("🔎 원문 보기", key=f"m9_jump_{idx}", width="stretch"):
                            _navigate_to("5", reg=i.source_reg, date=i.source_date, art=extract_base_article(i.source_ref), auto_run=True)

        if report["stale_official_by_reg"]:
            with st.expander(f"ℹ️ rule.krx.co.kr 구버전 bookid 링크 현황 ({s['stale_official_links']:,}건)", expanded=False):
                stale_df = pd.DataFrame(
                    [{"규정명": k, "구버전 링크 수": v} for k, v in report["stale_official_by_reg"].items()]
                )
                st.dataframe(stale_df, width="stretch", hide_index=True)

    # --- Tab 2: 규정 ↔ 세칙 위임 정합성 ---
    with tab_del:
        del_data = report["delegation"]
        st.markdown("##### 📊 상위 규정 ↔ 시행세칙 위임 커버리지 현황")
        st.dataframe(pd.DataFrame(del_data["pair_summaries"]), width="stretch", hide_index=True)

        unimpl_all = [f for f in del_data["findings"] if f.status == "UNIMPLEMENTED"]
        parent_opts = ["전체 상위규정"] + sorted({p["상위규정"] for p in del_data["pair_summaries"]})
        sel_parent = st.selectbox("미수임 의심 조항 필터 (상위규정)", parent_opts, key="m9_del_parent")
        unimpl_view = [f for f in unimpl_all if sel_parent == "전체 상위규정" or f.parent_reg == sel_parent]

        st.markdown(f"##### ⚠️ 세칙 수임(인용) 미확인 위임 조항 ({len(unimpl_view)}건)")
        if not unimpl_view:
            st.success("✅ 선택한 상위 규정의 모든 위임 조항이 파트너 시행세칙에서 수임 확인되었습니다.")
        else:
            st.dataframe(
                pd.DataFrame([
                    {
                        "상위규정": f.parent_reg,
                        "위임 조항": f.parent_ref,
                        "조명": f.parent_title,
                        "파트너 시행세칙": f.partner_reg,
                        "본문 발췌": f.snippet,
                    }
                    for f in unimpl_view
                ]),
                width="stretch",
                hide_index=True,
                height=360,
            )

        orphans = del_data.get("orphan_implementations") or []
        if orphans:
            st.markdown(f"##### 🔴 고아 수임 조항 (삭제·미존재 모규정 조문 근거: {len(orphans)}건)")
            st.dataframe(
                pd.DataFrame([
                    {
                        "시행세칙": o.source_reg,
                        "세칙 조항": o.source_ref,
                        "대상 모규정": o.target_reg,
                        "근거 조항": o.target_ref,
                        "진단": o.message,
                    }
                    for o in orphans
                ]),
                width="stretch",
                hide_index=True,
            )

    # --- Tab 3: 순환 참조 (Tarjan SCC) ---
    with tab_cyc:
        cc1, cc2 = st.columns([2, 1.5], vertical_alignment="center")
        with cc1:
            cyc_reg_flt = st.selectbox("규정 필터", ["전체 규정"] + reg_names, key="m9_cyc_reg")
        with cc2:
            inc_mutual = st.checkbox("ℹ️ 단순 2-hop 상호참조(INFO) 포함", value=False, key="m9_cyc_mutual")

        cyc_list = [
            c for c in report["cycles"]
            if (inc_mutual or c.severity == "WARNING")
            and (cyc_reg_flt == "전체 규정" or cyc_reg_flt in c.regulations)
        ]
        if not cyc_list:
            st.success("✅ 해당 조건에서 주의가 필요한 순환 참조 고리가 발견되지 않았습니다.")
        else:
            st.dataframe(
                pd.DataFrame([
                    {
                        "심각도": "🟡 WARN" if c.severity == "WARNING" else "ℹ️ INFO",
                        "순환 유형": c.cycle_type,
                        "SCC 조항 수": c.length,
                        "관련 규정": ", ".join(c.regulations),
                        "대표 순환 증인 경로": " → ".join(c.path),
                    }
                    for c in cyc_list
                ]),
                width="stretch",
                hide_index=True,
                height=440,
            )

    # --- Tab 4: 개정 영향도 시뮬레이터 ---
    with tab_imp:
        st.markdown("특정 조문을 **삭제하거나 번호를 변경·개정할 경우** 전체 24개 규정에서 연쇄적으로 영향을 받는 모든 조항과 파급 경로를 그래프 도달성(BFS)으로 증명합니다.")
        with st.form("m9_impact_form", border=False):
            ic1, ic2, ic3, ic4 = st.columns([2.2, 1.4, 1.0, 1.0], vertical_alignment="bottom")
            with ic1:
                imp_reg = st.selectbox("개정 대상 규정", reg_names, index=default_reg_index, key="m9_imp_reg")
            with ic2:
                imp_art = st.text_input("개정·삭제 가정 조문", value=DEFAULT_ART_NO, key="m9_imp_art", placeholder="예: 제20조의2, 67")
            with ic3:
                imp_depth = st.slider("연쇄 깊이 (hop)", min_value=1, max_value=4, value=3, key="m9_imp_depth")
            with ic4:
                run_imp = st.form_submit_button("💥 영향도 증명", type="primary", width="stretch")

        if run_imp and imp_art and imp_art.strip():
            norm_imp_art = normalize_article_query(imp_art.strip())
            imp_res = simulate_amendment_impact(report["graph"], imp_reg, norm_imp_art, max_depth=imp_depth)
            st.session_state["m9_imp_res"] = imp_res

        imp_res = st.session_state.get("m9_imp_res")
        if imp_res:
            k1, k2, k3, k4 = st.columns(4)
            k1.metric("대상 조문", f"{imp_res['target_art']}", "활성" if imp_res["exists_in_db"] else ("삭제됨" if imp_res["is_currently_deleted"] else "미존재"))
            k2.metric("1차 직접 영향", f"{imp_res['direct_count']}건")
            k3.metric("2차+ 연쇄 영향", f"{imp_res['transitive_count']}건")
            k4.metric("영향 받는 규정 수", f"{len(imp_res['affected_regulations'])}개")

            if imp_res["records"]:
                imp_df = pd.DataFrame(imp_res["records"])
                st.dataframe(imp_df, width="stretch", hide_index=True, height=400)
                st.download_button(
                    "📥 개정 영향도 엑셀 다운로드",
                    data=export_dataframe_to_excel(imp_df, sheet_name="개정영향도"),
                    file_name=f"개정영향도_{imp_res['target_reg'].replace(' ', '_')}_{imp_res['target_art']}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            else:
                st.info("해당 조문을 인용하는 본칙 조항이 발견되지 않았습니다.")

    # --- Tab 5: 구조 무결성 & Lean 4 형식명세 내보내기 ---
    with tab_lean:
        st.markdown("##### 🧱 구조적 정합성 검증 (중복 참조번호 · 불연속 항 · 빈 본문 · 본칙/부칙 순서)")
        struct_issues = report["structural_issues"]
        if not struct_issues:
            st.success("✅ 전체 규정에서 구조적 결함이 0건입니다.")
        else:
            st.dataframe(
                pd.DataFrame([
                    {
                        "심각도": si.severity,
                        "유형": si.category,
                        "규정명": si.source_reg,
                        "조항": si.source_ref,
                        "내용": si.message,
                    }
                    for si in struct_issues
                ]),
                width="stretch",
                hide_index=True,
            )

        st.markdown("---")
        st.markdown("##### 📐 Lean 4 형식검증 명세 (`.lean`) 자동 생성")
        st.caption(
            "선택한 규정의 활성/삭제 조문과 내부 참조 엣지를 **Lean 4 커널에서 `by decide`로 기계 증명 가능한 `.lean` 모듈**로 변환합니다. "
            "참조 결함이 0건이면 무결성 정리(`internal_reference_integrity`)가, 결함이 있으면 반례 정리(`reference_integrity_counterexample_exists`)가 자동 생성됩니다."
        )
        lc1, lc2 = st.columns([2.5, 1.2], vertical_alignment="bottom")
        with lc1:
            lean_reg = st.selectbox("Lean 4 명세 생성 규정", reg_names, index=default_reg_index, key="m9_lean_reg")
        lean_code = export_verification_to_lean4(report, target_reg=lean_reg)
        with lc2:
            st.download_button(
                "📥 Lean 4 파일 다운로드 (.lean)",
                data=lean_code.encode("utf-8"),
                file_name=f"KRX_{lean_reg.replace(' ', '_')}_Verify.lean",
                mime="text/plain",
                width="stretch",
            )
        st.code(lean_code, language="lean")


@st.cache_data(ttl=600)
def get_menu10_formal_report():
    """메뉴 10: 핵심 수치·조건 규칙 Z3/SMT + Lean 4 형식검증 통합 리포트 캐싱."""
    if not HAS_FORMAL_ENGINE:
        return None
    conn = get_connection()
    try:
        return run_phase3_formal_suite(conn, use_manifest_cache=True)
    finally:
        conn.close()


def export_formal_report_to_excel(suite: dict) -> bytes:
    """메뉴 10 핵심 규칙 형식검증 통합 리포트를 다중 시트 엑셀(.xlsx)로 변환."""
    out = io.BytesIO()
    ts = suite["tick_size"]
    cb = suite["circuit_breaker"]
    dl = suite["voluntary_delisting"]
    l4 = suite["lean4"]
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        prov_rows = [
            {
                "도메인 키": k,
                "규정명": p.get("regulation_name", ""),
                "개정일자": p.get("reg_date", ""),
                "추출 조항 수": p.get("clause_count", 0),
                "SHA-256": p.get("sha256", ""),
            }
            for k, p in suite.get("provenance", {}).items()
        ]
        _write_formatted_sheet(
            writer,
            pd.DataFrame(prov_rows) if prov_rows else pd.DataFrame([{"안내": "원문 출처 정보 없음"}]),
            "0_DB원문출처",
        )

        tick_rows = [
            {
                "구간": w.get("구간"),
                "대표 반례 가격": w.get("대표 반례 가격"),
                "코스닥(2022) 호가단위": w.get("코스닥(2022 구규정) 호가단위"),
                "코스닥(2026) 호가단위": w.get("코스닥(2026 현행) 호가단위"),
                "변화": w.get("변화"),
                "배수": w.get("배수"),
            }
            for w in ts["kosdaq_2022_vs_2026_diff"]["witnesses"]
        ]
        _write_formatted_sheet(
            writer,
            pd.DataFrame(tick_rows) if tick_rows else pd.DataFrame([{"안내": "차이 없음"}]),
            "1_호가단위_신구대조",
        )

        _write_formatted_sheet(
            writer,
            pd.DataFrame(ts["price_limit_diff"]["witnesses"]),
            "2_가격제한폭_반례",
        )
        _write_formatted_sheet(
            writer,
            pd.DataFrame([
                {"불변식": p["name"], "수식": p["formula"], "증명": "PROVED" if p["proved"] else "FAILED", "반례": p["counterexample"] or ""}
                for p in cb["properties"]
            ]),
            "3_서킷브레이커_불변식",
        )
        _write_formatted_sheet(
            writer,
            pd.DataFrame(cb["semantic_diff_witnesses"]),
            "4_서킷브레이커_신구대조",
        )
        _write_formatted_sheet(
            writer,
            pd.DataFrame([
                {"불변식": p["name"], "수식": p["formula"], "증명": "PROVED" if p["proved"] else "FAILED", "반례": p["counterexample"] or ""}
                for p in dl["properties"]
            ]),
            "5_자진상폐_불변식",
        )
        _write_formatted_sheet(
            writer,
            pd.DataFrame(dl["boundary_cases"]),
            "6_자진상폐_경계사례",
        )
        lean_rows = [
            {
                "모듈": m["module"],
                "경로": m["path"],
                "정리 수": m["theorem_count"],
                "sorry": m["sorry_count"],
                "axiom": m["axiom_count"],
                "검증": "VERIFIED" if m["verified"] else "FAILED",
                "소요(ms)": m["elapsed_ms"],
                "SHA-256": m["sha256"],
            }
            for m in l4.get("modules", [])
        ]
        _write_formatted_sheet(
            writer,
            pd.DataFrame(lean_rows) if lean_rows else pd.DataFrame([{"안내": "Lean 4 모듈 없음"}]),
            "7_Lean4_커널증명서",
        )
    return out.getvalue()


def _format_brackets_df(brackets: list) -> pd.DataFrame:
    rows = []
    for b in brackets:
        hi = f"{b.max_price:,}원 미만" if b.max_price is not None else "이상 (상한 없음)"
        rows.append({
            "최저 가격(이상)": f"{b.min_price:,}원",
            "최고 가격": hi,
            "호가가격단위": f"{b.tick_size:,}원",
            "근거 조항": b.source_ref,
        })
    return pd.DataFrame(rows)


def _render_menu10():
    st.subheader("🔬 핵심 수치·조건 규칙 형식검증 (Z3 SMT · Lean 4 커널 증명)")
    st.caption(
        "DB의 실제 규정 원문(SHA-256 출처 추적)으로부터 핵심 수치·상태기계·법적 요건을 Rule IR로 추출하고, "
        "**Z3 SMT 솔버**로 실시간 경계 반례·의미적 신구대조를 자동 합성하며 **Lean 4 커널**로 불변식을 수학적으로 증명합니다."
    )
    if not HAS_FORMAL_ENGINE:
        st.error("형식검증 엔진(`modules/formal_engine.py`) 또는 `z3-solver`를 로드할 수 없습니다.")
        return

    with st.spinner("실제 DB 원문을 기반으로 Z3 SMT 불변식 검증 및 의미적 신구대조를 실행 중입니다..."):
        suite = get_menu10_formal_report()
    if not suite:
        st.warning("형식검증 리포트를 생성할 수 없습니다.")
        return

    ts = suite["tick_size"]
    cb = suite["circuit_breaker"]
    dl = suite["voluntary_delisting"]
    l4 = st.session_state.get("m10_lean4_live") or suite["lean4"]

    z3_props = (
        ts["kospi_2026_verify"]["properties"]
        + ts["kosdaq_2026_verify"]["properties"]
        + cb["properties"]
        + dl["properties"]
    )
    z3_proved = sum(1 for p in z3_props if p["proved"])
    total_witnesses = (
        len(ts["kosdaq_2022_vs_2026_diff"]["witnesses"])
        + len(ts["etf_2023_vs_2026_diff"]["witnesses"])
        + len(ts["price_limit_diff"]["witnesses"])
        + len(cb["semantic_diff_witnesses"])
    )

    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric("Z3 불변식 증명", f"{z3_proved} / {len(z3_props)}", "100% PROVED" if z3_proved == len(z3_props) else "결함 검출")
    k2.metric("KOSPI ≡ KOSDAQ", "완전 동치" if ts["market_equivalence"]["equivalent"] else "차이 존재", "Z3 UNSAT 증명")
    k3.metric("의미적 신구대조 반례", f"{total_witnesses}건", "자동 합성(SMT)")
    k4.metric("Lean 4 커널 정리", f"{l4.get('total_theorems', 0)}개", "VERIFIED" if l4.get("all_verified") else "미검증")
    k5.metric("Lean 4 sorry / axiom", f"{l4.get('total_sorries', 0)}건", "무결 증명서")
    k6.metric("DB 원문 출처 해시", f"{len(suite.get('provenance', {}))}개 조문군", "SHA-256 고정")

    c_dl, c_ref = st.columns([2.2, 1.0], vertical_alignment="center")
    with c_dl:
        st.download_button(
            "📥 Phase 3 형식검증 통합 리포트 엑셀 다운로드 (.xlsx)",
            data=export_formal_report_to_excel(suite),
            file_name="KRX_핵심규칙_형식검증_Z3_Lean4.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    with c_ref:
        if st.button("🔄 Z3 검증 캐시 새로고침", key="m10_refresh", width="stretch"):
            get_menu10_formal_report.clear()
            st.rerun()

    with st.expander("🔐 DB 원문 출처(Provenance) SHA-256 및 추출 조문 확인", expanded=False):
        prov_rows = [
            {
                "도메인 키": k,
                "규정명": p.get("regulation_name", ""),
                "개정일자": p.get("reg_date", ""),
                "조항 수": p.get("clause_count", 0),
                "원문 SHA-256 (앞 16자리)": (p.get("sha256") or "")[:16],
            }
            for k, p in suite.get("provenance", {}).items()
        ]
        st.dataframe(pd.DataFrame(prov_rows), width="stretch", hide_index=True)

    tab_tick, tab_cb, tab_del, tab_lean = st.tabs([
        "📈 호가가격단위 · 가격제한폭 (Z3)",
        "🚨 서킷브레이커 3단계 FSM (Z3)",
        "🏛️ 자진 상장폐지 & 재량 분리 (Z3)",
        f"📐 Lean 4 커널 증명서 ({l4.get('total_theorems', 0)}정리)",
    ])

    # =========================================================
    # Tab 1: 호가가격단위 & 가격제한폭
    # =========================================================
    with tab_tick:
        st.markdown("##### ① DB 실시간 파싱 호가가격단위 구간표 & Z3 4대 불변식 (완전성·배타성·단조성·양수성)")
        tc1, tc2 = st.columns(2)
        with tc1:
            st.markdown(f"**유가증권시장 현행 ({len(ts['kospi_2026_brackets'])}구간 · 세칙 제32조제②항)**")
            st.dataframe(_format_brackets_df(ts["kospi_2026_brackets"]), width="stretch", hide_index=True)
            st.dataframe(
                pd.DataFrame([
                    {"불변식": p["name"], "상태": "✅ PROVED" if p["proved"] else f"❌ 반례: {p['counterexample']}"}
                    for p in ts["kospi_2026_verify"]["properties"]
                ]),
                width="stretch",
                hide_index=True,
            )
        with tc2:
            st.markdown(f"**코스닥시장 현행 ({len(ts['kosdaq_2026_brackets'])}구간 · 세칙 제18조제②항)**")
            st.dataframe(_format_brackets_df(ts["kosdaq_2026_brackets"]), width="stretch", hide_index=True)
            if ts["market_equivalence"]["equivalent"]:
                st.success(
                    f"✅ **시장 간 완전 동치 증명 완료 (Z3 UNSAT, {ts['market_equivalence']['elapsed_ms']} ms)**: "
                    "모든 양의 정수 가격 `p ≥ 1`에 대해 유가증권시장과 코스닥시장의 현행 주권 호가가격단위가 수학적으로 완전히 일치합니다."
                )
            else:
                st.error("❌ 시장 간 호가가격단위 차이가 발견되었습니다.")

        st.markdown("---")
        st.markdown("##### ② Z3 의미적 신구대조 (Semantic Diff) — 구규정 vs 현행 자동 반례 합성")
        sd1, sd2 = st.columns(2)
        with sd1:
            st.markdown("**코스닥 주권 호가단위: 2022 구규정(5구간) vs 2026 현행(7구간)**")
            st.dataframe(pd.DataFrame(ts["kosdaq_2022_vs_2026_diff"]["witnesses"]), width="stretch", hide_index=True)
        with sd2:
            st.markdown("**유가증권 ETF/ETN 호가단위: 2023.01(일괄 5원) vs 2026 현행(2,000원 미만 1원)**")
            st.dataframe(pd.DataFrame(ts["etf_2023_vs_2026_diff"]["witnesses"]), width="stretch", hide_index=True)
            st.markdown("**가격제한폭 포함 불변식: 2014(±15%) ⊂ 2026(±30%) ⊂ 신규상장일(60%~400%)**")
            st.dataframe(pd.DataFrame(ts["price_limit_diff"]["witnesses"]), width="stretch", hide_index=True)

        st.markdown("---")
        st.markdown("##### ③ 인터랙티브 호가·가격제한폭 적합성 판정기 (규정 제20조·제21조 + 세칙 제31조·제32조)")
        with st.form("m10_price_limit_form", border=True):
            pc1, pc2, pc3, pc4, pc5 = st.columns([1.2, 1.2, 1.6, 0.9, 1.0], vertical_alignment="bottom")
            with pc1:
                sim_base = st.number_input("기준가격 (원)", min_value=1, max_value=10_000_000, value=10000, step=100)
            with pc2:
                sim_order = st.number_input("제출 호가 (원)", min_value=1, max_value=40_000_000, value=11510, step=10)
            with pc3:
                regime_map = {
                    "2026 현행 일반 (±30%)": "2026_regular",
                    "2014 구규정 (±15%)": "2014_regular",
                    "2026 신규상장일 (60%~400%)": "2026_ipo",
                    "정리매매종목 (가격제한 없음)": "2026_liquidation",
                }
                sel_regime_lbl = st.selectbox("적용 가격제한폭 제도", list(regime_map.keys()))
            with pc4:
                sim_mult = st.selectbox("배율(ETF)", [1, 2, 3], index=0)
            with pc5:
                st.form_submit_button("🧮 적합성 판정", type="primary", width="stretch")

        pl_res = evaluate_price_limit(
            int(sim_base),
            int(sim_order),
            regime=regime_map[sel_regime_lbl],
            leverage_mult=int(sim_mult),
            brackets=ts["kospi_2026_brackets"],
        )
        pl_old = evaluate_price_limit(
            int(sim_base),
            int(sim_order),
            regime="2014_regular",
            leverage_mult=int(sim_mult),
            brackets=ts["kospi_2026_brackets"],
        )
        if pl_res["accepted"]:
            st.success(f"✅ **수용(ACCEPTED)** — {pl_res['reason']}")
        else:
            st.error(f"❌ **거부(REJECTED)** — {pl_res['reason']}")
        if regime_map[sel_regime_lbl] != "2014_regular" and pl_res["accepted"] != pl_old["accepted"]:
            st.info(
                f"🔍 **의미적 신구대조 감지**: 동일 호가 `{int(sim_order):,}원`은 **2014 구규정(±15%, "
                f"{pl_old['lower_limit']:,}~{pl_old['upper_limit']:,}원)**에서는 "
                f"{'수용' if pl_old['accepted'] else '거부'}되지만, 현재 선택 제도에서는 "
                f"{'수용' if pl_res['accepted'] else '거부'}됩니다!"
            )

        st.markdown("---")
        st.markdown("##### ④ 실시간 Z3 경계 결함(공백·중복·단조성 위반) 반례 합성 실험실")
        st.caption("개정안 초안 작성 시 흔히 발생하는 구간 누락·중첩·단조성 역전을 고의로 주입하여 Z3 SMT 솔버가 정확한 반례 가격을 자동 탐색하는지 시험합니다.")
        preset = st.radio(
            "결함 시나리오 선택",
            [
                "공백(Gap) 결함 주입: 2,000~4,900원 (4,900~4,999원 누락)",
                "중복(Overlap) 결함 주입: 2,000~5,500원 (5,000~5,499원 중첩)",
                "단조성 위반 주입: 50,000~200,000원 호가단위를 20원으로 오기",
                "정상 현행 7구간 (결함 없음)",
            ],
            horizontal=False,
            key="m10_defect_preset",
        )
        test_bks = [TickBracket(b.min_price, b.max_price, b.tick_size, b.source_ref) for b in ts["kospi_2026_brackets"]]
        if preset.startswith("공백"):
            test_bks[1] = TickBracket(2000, 4900, 5, "개정안(공백 결함)")
        elif preset.startswith("중복"):
            test_bks[1] = TickBracket(2000, 5500, 5, "개정안(중복 결함)")
        elif preset.startswith("단조성"):
            test_bks[4] = TickBracket(50000, 200000, 20, "개정안(단조성 위반)")
        bug_res = verify_tick_brackets_z3(test_bks)
        if bug_res["all_proved"]:
            st.success(f"✅ Z3 검증 통과 ({bug_res['elapsed_ms']} ms): 모든 양의 정수 가격에 대해 공백·중복·단조성 위반이 0건입니다.")
        else:
            st.error(f"🚨 Z3 결함 검출 ({bug_res['elapsed_ms']} ms)! 아래 수학적 반례가 자동 합성되었습니다:")
            for pr in bug_res["properties"]:
                if not pr["proved"]:
                    st.warning(f"**❌ {pr['name']}** (`{pr['formula']}`)  \n→ Z3 반례: `{pr['counterexample']}`")

    # =========================================================
    # Tab 2: 서킷브레이커 3단계 FSM
    # =========================================================
    with tab_cb:
        st.markdown("##### ① 서킷브레이커 3단계 FSM 5대 안전성 불변식 (규정 제25조 + 세칙 제39조)")
        st.dataframe(
            pd.DataFrame([
                {
                    "안전성 불변식": p["name"],
                    "형식 논리식": p["formula"],
                    "Z3 증명": "✅ PROVED (UNSAT)" if p["proved"] else f"❌ 반례: {p['counterexample']}",
                }
                for p in cb["properties"]
            ]),
            width="stretch",
            hide_index=True,
        )

        st.markdown("##### ② 2014 구규정(단일 10%) vs 2026 현행(8%·15%·20% 3단계) 의미적 신구대조 반례")
        st.dataframe(pd.DataFrame(cb["semantic_diff_witnesses"]), width="stretch", hide_index=True)

        st.markdown("---")
        st.markdown("##### ③ 인터랙티브 서킷브레이커 2014 vs 2026 실시간 비교 시뮬레이터")
        with st.form("m10_cb_sim_form", border=True):
            cbc1, cbc2, cbc3 = st.columns(3)
            with cbc1:
                cb_stage = st.selectbox("현재 당일 발동 단계", [0, 1, 2, 3], format_func=lambda x: f"{x}단계 ({['미발동', '1단계 완료', '2단계 완료', '3단계 종결'][x]})")
                cb_drop = st.number_input("직전일 대비 지수 하락률 (%)", min_value=0.0, max_value=50.0, value=8.5, step=0.5)
            with cbc2:
                cb_extra = st.number_input("직전 중단 시점 대비 추가 하락률 (%)", min_value=0.0, max_value=30.0, value=1.5, step=0.5)
                cb_dur = st.number_input("하락 지속 시간 (초)", min_value=0, max_value=600, value=60, step=10)
            with cbc3:
                cb_open = st.number_input("장 개시 후 경과 (분)", min_value=0, max_value=390, value=30, step=5)
                cb_close = st.number_input("장 종료까지 잔여 시간 (분)", min_value=0, max_value=390, value=120, step=5)
            st.form_submit_button("🚨 서킷브레이커 신구 판정 비교", type="primary")

        cb_14 = evaluate_circuit_breaker(
            stage=int(cb_stage), drop_pct=float(cb_drop), extra_drop_pct=float(cb_extra),
            duration_sec=int(cb_dur), mins_after_open=int(cb_open), mins_before_close=int(cb_close), version="2014",
        )
        cb_26 = evaluate_circuit_breaker(
            stage=int(cb_stage), drop_pct=float(cb_drop), extra_drop_pct=float(cb_extra),
            duration_sec=int(cb_dur), mins_after_open=int(cb_open), mins_before_close=int(cb_close), version="2026",
        )
        cc_l, cc_r = st.columns(2)
        with cc_l:
            with st.container(border=True):
                st.markdown("**📜 2014 구규정 (제25조 단일 10%)**")
                st.info(cb_14["action_label"])
                st.caption(cb_14["reason"])
        with cc_r:
            with st.container(border=True):
                st.markdown("**⚡ 2026 현행 규정 (제25조 + 세칙 제39조 3단계)**")
                if cb_26["action_code"] == 3:
                    st.error(cb_26["action_label"])
                elif cb_26["action_code"] > 0:
                    st.warning(cb_26["action_label"])
                else:
                    st.success(cb_26["action_label"])
                st.caption(cb_26["reason"])
        if cb_14["action_code"] != cb_26["action_code"]:
            st.warning("🔍 **규정 개정에 따른 실질적 판정 분기(Semantic Divergence)**가 발생한 시나리오입니다!")

    # =========================================================
    # Tab 3: 자진 상장폐지 & 재량 영역 분리
    # =========================================================
    with tab_del:
        st.markdown("##### ① 유가증권시장 상장규정 제7조 5대 논리 불변식 (기계 판정 vs 제4항제4호 재량 분리)")
        st.dataframe(
            pd.DataFrame([
                {
                    "논리 불변식": p["name"],
                    "형식 논리식": p["formula"],
                    "Z3 증명": "✅ PROVED (UNSAT)" if p["proved"] else f"❌ 반례: {p['counterexample']}",
                }
                for p in dl["properties"]
            ]),
            width="stretch",
            hide_index=True,
        )

        st.markdown("##### ② Z3 자동 추출 경계 사례 (Boundary Witnesses)")
        st.dataframe(pd.DataFrame(dl["boundary_cases"]), width="stretch", hide_index=True)

        st.markdown("---")
        st.markdown("##### ③ 인터랙티브 자진 상장폐지 요건 판정기 (유가증권시장 상장규정 제7조)")
        with st.form("m10_delist_form", border=True):
            dc1, dc2, dc3 = st.columns(3)
            with dc1:
                sel_sec = st.selectbox(
                    "증권 유형",
                    list(SECURITY_TYPES.keys()),
                    index=5,
                    format_func=lambda k: SECURITY_TYPES[k],
                )
            with dc2:
                dl_hold = st.number_input("발행인·LP 보유비율 (%)", min_value=0.0, max_value=100.0, value=95.0, step=0.5)
                dl_days = st.number_input("상장기간 (일 · '1년 경과' = 366일 이상)", min_value=0, max_value=5000, value=365, step=1)
            with dc3:
                dl_kosdaq = st.checkbox("코스닥시장 이전상장 목적 (제4항제1호)", value=False)
                dl_disc = st.checkbox("거래소의 심의불요 재량 인정 가정 (제4항제4호)", value=False)
            st.form_submit_button("⚖️ 상장폐지 요건·재량 판정", type="primary")

        dl_res = evaluate_voluntary_delisting(
            sec_type=int(sel_sec),
            holding_pct=float(dl_hold),
            listing_days=int(dl_days),
            moving_to_kosdaq=bool(dl_kosdaq),
            exchange_discretion_exempt=bool(dl_disc),
        )
        rc1, rc2 = st.columns([3.5, 1.0], vertical_alignment="center")
        with rc1:
            if dl_res["can_apply"]:
                st.success(f"✅ **신청 가능** — {dl_res['apply_reason']}")
            else:
                st.error(f"❌ **신청 불가** — {dl_res['apply_reason']}")
            if dl_res["is_discretionary_zone"]:
                st.warning(f"⚖️ **[거래소 재량 영역 분리]** {dl_res['review_label']}")
            else:
                st.info(f"🤖 **[기계 결정 영역]** {dl_res['review_label']}")
            st.caption("근거 조항: " + " · ".join(dl_res["citations"]))
        with rc2:
            if st.button("🔎 상장규정 제7조 원문", key="m10_jump_delist", width="stretch"):
                _navigate_to("5", reg="유가증권시장 상장규정", art="제7조", auto_run=True)

    # =========================================================
    # Tab 4: Lean 4 커널 증명서
    # =========================================================
    with tab_lean:
        lc_top1, lc_top2 = st.columns([3.0, 1.2], vertical_alignment="center")
        with lc_top1:
            mode_txt = "실시간 로컬 Lean 4 커널 검증" if l4.get("live_kernel_available") else "사전 검증 증명서(formal/proof_manifest.json) 로드"
            st.markdown(f"**검증 모드**: `{mode_txt}` · **버전**: `{l4.get('lean_version') or 'N/A'}` · **검증 시각**: `{l4.get('verified_at') or '-'}`")
        with lc_top2:
            if st.button("🔄 Lean 4 커널 실시간 재검증", key="m10_rerun_lean", width="stretch"):
                with st.spinner("Lean 4 커널로 3개 형식증명 모듈을 컴파일 검증 중입니다..."):
                    fresh_l4 = verify_lean4_files(save_manifest=False)
                st.session_state["m10_lean4_live"] = fresh_l4
                l4 = fresh_l4
                if fresh_l4.get("live_kernel_available") and fresh_l4.get("all_verified"):
                    st.success(f"✅ Lean 4 커널 재검증 완료! ({fresh_l4['total_theorems']}개 정리, sorry 0건)")
                elif not fresh_l4.get("live_kernel_available"):
                    st.info("ℹ️ 현재 실행 환경에는 `lean` 바이너리가 설치되어 있지 않아 사전 증명서(`formal/proof_manifest.json`)를 표시합니다.")

        mods = l4.get("modules", [])
        if mods:
            st.dataframe(
                pd.DataFrame([
                    {
                        "Lean 4 모듈": m["module"],
                        "검증 상태": "✅ KERNEL VERIFIED" if m["verified"] else "❌ FAILED",
                        "증명 정리 수": m["theorem_count"],
                        "sorry": m["sorry_count"],
                        "axiom": m["axiom_count"],
                        "커널 소요(ms)": m["elapsed_ms"],
                        "소스 SHA-256": (m["sha256"] or "")[:16],
                    }
                    for m in mods
                ]),
                width="stretch",
                hide_index=True,
            )

            mod_names = [m["module"] for m in mods]
            sel_mod_name = st.selectbox("증명 모듈 상세 및 Lean 4 소스 코드 보기", mod_names, key="m10_lean_mod_sel")
            sel_mod = next(m for m in mods if m["module"] == sel_mod_name)
            st.markdown(f"**증명된 정리 ({sel_mod['theorem_count']}개)**: " + ", ".join(f"`{t}`" for t in sel_mod.get("theorems", [])))

            lean_path = Path(FORMAL_DIR).parent / sel_mod["path"]
            if lean_path.exists():
                lean_src = lean_path.read_text(encoding="utf-8")
                st.download_button(
                    f"📥 {sel_mod['module']}.lean 다운로드",
                    data=lean_src.encode("utf-8"),
                    file_name=f"{sel_mod['module']}.lean",
                    mime="text/plain",
                )
                st.code(lean_src, language="lean")


def render_app():
    """메인 Streamlit 애플리케이션 엔트리포인트"""
    st.set_page_config(page_title="금융 규정 검색 시스템", layout="wide", page_icon="⚡")
    _inject_custom_css()

    # 1. 앱 기동 시 DB 초기화 및 누락 HWP 자동 동기화 1회 실행
    ensure_db_initialized(is_postgres())
    db_stats = get_db_stats()
    reg_names = get_regulation_names()
    default_reg_index = reg_names.index(PREFERRED_REG_NAME) if PREFERRED_REG_NAME in reg_names else 0

    # 2. 최초 URL 쿼리 파라미터(?menu=...&reg=...&art=...) 복원 및 보류 네비게이션 반영 (위젯 생성 전!)
    _init_from_query_params()
    _apply_pending_navigation(reg_names)

    # 3. 사이드바 및 타이틀 렌더링
    menu = _render_sidebar(db_stats, reg_names)
    st.title(f"⚡ {menu}")

    # 4. 선택된 메뉴 본문 렌더링
    if menu == MENU_NAMES["1"]:
        _render_menu1(reg_names)
    elif menu == MENU_NAMES["2"]:
        _render_menu2(reg_names, default_reg_index)
    elif menu == MENU_NAMES["3"]:
        _render_menu3(reg_names, default_reg_index)
    elif menu == MENU_NAMES["4"]:
        _render_menu4(reg_names, default_reg_index)
    elif menu == MENU_NAMES["5"]:
        _render_menu5(reg_names, default_reg_index)
    elif menu == MENU_NAMES["6"]:
        _render_menu6(reg_names)
    elif menu == MENU_NAMES["7"]:
        _render_menu7(reg_names, default_reg_index)
    elif menu == MENU_NAMES["8"]:
        _render_menu8(reg_names)
    elif menu == MENU_NAMES["9"]:
        _render_menu9(reg_names, default_reg_index)
    elif menu == MENU_NAMES["10"]:
        _render_menu10()

    # 5. 현재 조회 상태를 URL 쿼리 파라미터에 동기화 (북마크 및 공유 링크 지원)
    _sync_query_params(menu)


if __name__ == "__main__":
    render_app()
