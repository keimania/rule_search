#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
한국거래소 법무포털(rule.krx.co.kr) 규정 본문 HTML 정밀 파서.

주요 특징:
- regulationView.do HTML DOM(#regulCont / #innerbody)을 직접 순회하여
  편/장/절/조/항/호/목 및 본칙/부칙을 태그 구조 기반으로 100% 정확히 분리
- 기존 규정_txt_to_csv.py 및 app.py와 완전히 동일한 12컬럼 DataFrame 계약 유지
  ["구분", "장번호", "장명", "절번호", "절명", "참조번호", "조명", "조", "항", "호", "목", "내용"]
- HTML <table>을 2차원 행렬(rowspan/colspan 보정) + Markdown + 검색용 인라인 요약으로 보존
- 공식 법령 상호참조 링크(<a class="lawlk">)와 별표·서식(#byullist) 메타데이터 구조화 추출
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import pandas as pd
from bs4 import BeautifulSoup, NavigableString, Tag

from modules.krx_client import normalize_krx_title, parse_krx_date
from 규정_txt_to_csv import (
    _CIRCLED_CHARS,
    format_ho_ref,
    repair_hwp_garbled_text,
)

COLUMNS = ["구분", "장번호", "장명", "절번호", "절명", "참조번호", "조명", "조", "항", "호", "목", "내용"]

_ARTICLE_HEAD_RE = re.compile(r"^(제\s*\d+\s*조(?:\s*의\s*\d+)?)")
_HANG_START_RE = re.compile(rf"^([{_CIRCLED_CHARS}])\s*(.*)", re.S)
_HANG_SPLIT_RE = re.compile(rf"(?:^|\n)\s*([{_CIRCLED_CHARS}])")
_HO_START_RE = re.compile(r"^(\d+(?:의\d+)*)\.\s*(.*)", re.S)
_MOK_START_RE = re.compile(r"^([가-하])\.\s*(.*)", re.S)
_PYUN_RE = re.compile(r"^제\s*(\d+)\s*편\s*(.*)$")
_JANG_RE = re.compile(r"^제\s*(\d+)\s*장\s*(.*)$")
_JEOL_RE = re.compile(r"^제\s*(\d+)\s*절\s*(.*)$")
_BLOCK_CLAUSE_IDS = {"hang", "ho", "mok"}


@dataclass
class ParsedTable:
    ref_no: str
    is_addendum: bool
    table_index: int
    headers: List[str]
    rows: List[List[str]]
    markdown: str


@dataclass
class OfficialLink:
    source_ref_no: str
    is_addendum: bool
    target_bookid: str
    target_anchor: str
    link_text: str
    link_type: str  # "krx_rule" | "external_law" | "other"


@dataclass
class AnnexAttachment:
    title: str
    pcfilename: str
    serverfile: str
    folder: str


@dataclass
class ParsedRegulation:
    clauses_df: pd.DataFrame
    header_meta: Dict[str, str]
    tables: List[ParsedTable] = field(default_factory=list)
    official_links: List[OfficialLink] = field(default_factory=list)
    annexes: List[AnnexAttachment] = field(default_factory=list)
    source_sha256: str = ""


def _clean_ws(text: Optional[str]) -> str:
    if not text:
        return ""
    s = repair_hwp_garbled_text(str(text))
    s = s.replace("\xa0", " ").replace("\u3000", " ").replace("\t", " ")
    return re.sub(r"\s+", " ", s).strip()


def _normalize_article_id(raw_id: str) -> str:
    return re.sub(r"\s+", "", raw_id or "")


def _split_article_header(full_lead: str) -> Tuple[str, str, str, bool]:
    """
    '제6조의4(지수차익거래의 정의 및 형태<개정 2021. 3. 12.>) 본문...' 또는
    '제5조 삭제 <2019. 7. 11.>'에서 (article_id, title, body, is_deleted) 추출.
    """
    s = full_lead.strip()
    m = _ARTICLE_HEAD_RE.match(s)
    if not m:
        return "", "", s, False

    article_id = _normalize_article_id(m.group(1))
    after = s[m.end():].lstrip()

    if after.startswith("삭제"):
        return article_id, "삭제", f"{article_id} {after}".strip(), True

    title = ""
    body = after
    if after.startswith("("):
        depth = 0
        close_idx = -1
        for pos, ch in enumerate(after):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close_idx = pos
                    break
        if close_idx != -1:
            title = after[1:close_idx].strip()
            body = after[close_idx + 1:].lstrip()

    return article_id, title, body, False


def _parse_html_table(table_tag: Tag) -> Tuple[List[str], List[List[str]], str, str]:
    """
    HTML <table> 태그를 rowspan/colspan 보정된 2차원 그리드, GFM Markdown, 검색용 인라인 요약으로 변환.
    """
    raw_rows = table_tag.find_all("tr")
    if not raw_rows:
        return [], [], "", ""

    grid: List[List[str]] = []
    spans: Dict[Tuple[int, int], str] = {}

    for r_idx, tr in enumerate(raw_rows):
        row_cells: List[str] = []
        c_idx = 0
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            cells = tr.find_all(["th", "td"])
        for cell in cells:
            while (r_idx, c_idx) in spans:
                row_cells.append(spans.pop((r_idx, c_idx)))
                c_idx += 1

            txt = _clean_ws(cell.get_text(" ", strip=True))
            try:
                colspan = max(1, int(cell.get("colspan") or 1))
            except (ValueError, TypeError):
                colspan = 1
            try:
                rowspan = max(1, int(cell.get("rowspan") or 1))
            except (ValueError, TypeError):
                rowspan = 1

            for dc in range(colspan):
                val = txt if dc == 0 else ""
                row_cells.append(val)
                for dr in range(1, rowspan):
                    spans[(r_idx + dr, c_idx + dc)] = val
            c_idx += colspan

        while (r_idx, c_idx) in spans:
            row_cells.append(spans.pop((r_idx, c_idx)))
            c_idx += 1

        if any(cell_txt for cell_txt in row_cells):
            grid.append(row_cells)

    if not grid:
        return [], [], "", ""

    max_cols = max(len(r) for r in grid)
    norm_grid = [r + [""] * (max_cols - len(r)) for r in grid]

    headers = norm_grid[0]
    body_rows = norm_grid[1:] if len(norm_grid) > 1 else []

    # Markdown 표 생성
    def _esc_md(val: str) -> str:
        return val.replace("|", "\\|").replace("\n", " ")

    md_lines = [
        "| " + " | ".join(_esc_md(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for br in body_rows:
        md_lines.append("| " + " | ".join(_esc_md(v) for v in br) + " |")
    markdown = "\n".join(md_lines)

    # 본문 인라인 검색용 요약 (표 내부의 모든 수치/용어가 메뉴 6 키워드 검색에 걸리도록 보존)
    compact_rows = [" / ".join(v for v in row if v) for row in norm_grid]
    inline_summary = "[표: " + " | ".join(r for r in compact_rows if r) + "]"

    return headers, body_rows, markdown, inline_summary


def _extract_links_from_node(node: Tag, source_ref_no: str, is_addendum: bool) -> List[OfficialLink]:
    """노드 내 <a class="lawlk"> 공식 법령 링크 추출 (하위 #hang/#ho/#mok 내부는 중복 방지를 위해 제외)."""
    links: List[OfficialLink] = []
    if not isinstance(node, Tag):
        return links

    for a in node.find_all("a", class_="lawlk"):
        # 현재 노드의 직속 범위가 아닌 하위 절(hang/ho/mok)에 속하면 스킵
        ancestor = a.parent
        belongs_to_child_block = False
        while ancestor is not None and ancestor is not node:
            if isinstance(ancestor, Tag) and ancestor.name == "div" and ancestor.get("id") in _BLOCK_CLAUSE_IDS:
                belongs_to_child_block = True
                break
            ancestor = ancestor.parent
        if belongs_to_child_block:
            continue

        href = a.get("href") or ""
        onclick = a.get("onclick") or ""
        raw_js = f"{href} {onclick}"
        text = _clean_ws(a.get_text(" ", strip=True))
        if not text:
            continue

        m_rule = re.search(r"link\(\s*'([^']*)'\s*,\s*'([^']*)'\s*\)", raw_js)
        m_law = re.search(r"link_law\(\s*'([^']*)'\s*,\s*'([^']*)'", raw_js)
        if m_rule:
            links.append(
                OfficialLink(
                    source_ref_no=source_ref_no,
                    is_addendum=is_addendum,
                    target_bookid=m_rule.group(1),
                    target_anchor=m_rule.group(2),
                    link_text=text,
                    link_type="krx_rule",
                )
            )
        elif m_law:
            links.append(
                OfficialLink(
                    source_ref_no=source_ref_no,
                    is_addendum=is_addendum,
                    target_bookid=m_law.group(1),
                    target_anchor=m_law.group(2),
                    link_text=text,
                    link_type="external_law",
                )
            )
        else:
            links.append(
                OfficialLink(
                    source_ref_no=source_ref_no,
                    is_addendum=is_addendum,
                    target_bookid="",
                    target_anchor="",
                    link_text=text,
                    link_type="other",
                )
            )
    return links


def _render_inline_and_tables(
    nodes: List,
    source_ref_no: str,
    is_addendum: bool,
    tables_out: List[ParsedTable],
    links_out: List[OfficialLink],
    table_counter: List[int],
    preserve_newlines: bool = False,
) -> str:
    """
    주어진 인라인/블록 노드 리스트에서 텍스트를 렌더링하면서
    내부 <table> 및 <a class="lawlk">를 구조화 수집.
    """
    pieces: List[str] = []

    def _walk(el) -> None:
        if isinstance(el, NavigableString):
            pieces.append(str(el))
            return
        if not isinstance(el, Tag):
            return
        if el.name in ("script", "style", "img"):
            return
        if el.name == "br":
            pieces.append("\n" if preserve_newlines else " ")
            return
        if el.name == "table":
            headers, rows, md, summary = _parse_html_table(el)
            if headers or rows:
                table_counter[0] += 1
                tables_out.append(
                    ParsedTable(
                        ref_no=source_ref_no,
                        is_addendum=is_addendum,
                        table_index=table_counter[0],
                        headers=headers,
                        rows=rows,
                        markdown=md,
                    )
                )
                pieces.append(f" {summary} ")
            return
        if el.name == "a" and "lawlk" in (el.get("class") or []):
            if links_out is not None:
                href = el.get("href") or ""
                onclick = el.get("onclick") or ""
                raw_js = f"{href} {onclick}"
                text = _clean_ws(el.get_text(" ", strip=True))
                if text:
                    m_rule = re.search(r"link\(\s*'([^']*)'\s*,\s*'([^']*)'\s*\)", raw_js)
                    m_law = re.search(r"link_law\(\s*'([^']*)'\s*,\s*'([^']*)'", raw_js)
                    if m_rule:
                        links_out.append(
                            OfficialLink(
                                source_ref_no=source_ref_no,
                                is_addendum=is_addendum,
                                target_bookid=m_rule.group(1),
                                target_anchor=m_rule.group(2),
                                link_text=text,
                                link_type="krx_rule",
                            )
                        )
                    elif m_law:
                        links_out.append(
                            OfficialLink(
                                source_ref_no=source_ref_no,
                                is_addendum=is_addendum,
                                target_bookid=m_law.group(1),
                                target_anchor=m_law.group(2),
                                link_text=text,
                                link_type="external_law",
                            )
                        )
            pieces.append(el.get_text())
            return

        for child in el.children:
            _walk(child)
        if el.name in ("p", "div", "li"):
            pieces.append("\n" if preserve_newlines else " ")

    for n in nodes:
        _walk(n)

    raw = "".join(pieces)
    if preserve_newlines:
        lines = [_clean_ws(ln) for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)
    return _clean_ws(raw)


def _extract_header_meta(soup: BeautifulSoup) -> Dict[str, str]:
    """#regulCont 상단의 규정명·제개정 헤더·공포일·시행일·공포번호 추출."""
    meta = {
        "title": "",
        "rev_header": "",
        "rev_type": "",
        "promul_date": "",
        "promul_no": "",
        "effective_date": "",
    }
    cont = soup.select_one("#regulCont") or soup
    p_title = cont.select_one("p.title")
    if p_title:
        meta["title"] = normalize_krx_title(p_title.get_text(" ", strip=True))

    # '[일부개정 2026. 9. 9 규정 제2497호 <시행일 : 2026. 9. 14>]'
    for p in cont.select("p.jang")[:3]:
        txt = _clean_ws(p.get_text(" ", strip=True))
        if txt.startswith("[") and txt.endswith("]"):
            meta["rev_header"] = txt
            m_type = re.search(r"\[\s*((?:\(타\)\s*)?(?:일부개정|전부개정|제정|폐지|타규정개정))", txt)
            if m_type:
                meta["rev_type"] = re.sub(r"\s+", " ", m_type.group(1)).strip()

            # 공포일: 대괄호 시작부 날짜
            m_prom = re.search(r"\]?[^\<]*?(\d{4}\.\s*\d{1,2}\.\s*\d{1,2}\.?)", txt)
            if m_prom:
                p_dt, is_sent = parse_krx_date(m_prom.group(1))
                if not is_sent:
                    meta["promul_date"] = p_dt

            m_pno = re.search(r"((?:규정|세칙|지침|기준|요령|정관)?\s*제\s*\d+\s*호)", txt)
            if m_pno:
                meta["promul_no"] = re.sub(r"\s+", " ", m_pno.group(1)).strip()

            m_eff = re.search(r"시행일\s*[:：]\s*([^>\]]+)", txt)
            if m_eff:
                e_dt, is_sent = parse_krx_date(m_eff.group(1))
                if not is_sent:
                    meta["effective_date"] = e_dt
            break
    return meta


def _extract_annexes(soup: BeautifulSoup) -> List[AnnexAttachment]:
    """사이드바 #byullist의 별표·서식 첨부파일 목록 추출."""
    annexes: List[AnnexAttachment] = []
    for p in soup.select("#byullist .attachText"):
        title = _clean_ws(p.get_text(" ", strip=True))
        sp = p.select_one("[onclick]")
        onclick = sp.get("onclick") if sp else ""
        pcfile = srvfile = folder = ""
        m = re.search(r"downFile(?:View|Rule)\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'", onclick or "")
        if m:
            pcfile, srvfile, folder = m.group(1), m.group(2), m.group(3)
        if title or srvfile:
            annexes.append(AnnexAttachment(title=title, pcfilename=pcfile, serverfile=srvfile, folder=folder))
    return annexes


def parse_krx_regulation_html(html: str, source_sha256: str = "") -> ParsedRegulation:
    """
    rule.krx.co.kr regulationView.do HTML 전문을 파싱하여 ParsedRegulation 반환.
    """
    if not source_sha256:
        source_sha256 = hashlib.sha256((html or "").encode("utf-8")).hexdigest()

    soup = BeautifulSoup(html or "", "lxml")
    header_meta = _extract_header_meta(soup)
    annexes = _extract_annexes(soup)

    cont = soup.select_one("#regulCont #innerbody") or soup.select_one("#regulCont")
    if cont is None:
        empty_df = pd.DataFrame(columns=COLUMNS)
        return ParsedRegulation(
            clauses_df=empty_df,
            header_meta=header_meta,
            tables=[],
            official_links=[],
            annexes=annexes,
            source_sha256=source_sha256,
        )

    rows_raw: List[Dict[str, str]] = []
    tables_out: List[ParsedTable] = []
    links_out: List[OfficialLink] = []
    table_counter = [0]

    # 현재 계층 컨텍스트
    current_pyun_no = ""
    current_pyun_title = ""
    current_ch_no = ""
    current_ch_title = ""
    current_se_no = ""
    current_se_title = ""
    in_addendum = False
    addendum_unnamed_seq = 0

    def _make_row(
        article_id: str,
        title: str,
        hang: str,
        ho: str,
        mok: str,
        content: str,
        ref_no: str,
    ) -> Dict[str, str]:
        if mok != "0":
            level = "목"
        elif ho != "0":
            level = "호"
        elif hang != "0":
            level = "항"
        else:
            level = "조"

        ch_no = current_ch_no or (f"제{current_pyun_no}편" if (current_pyun_no and not in_addendum) else "")
        ch_title = current_ch_title or (current_pyun_title if (current_pyun_no and not in_addendum) else "")
        return {
            "구분": level,
            "장번호": _clean_ws(ch_no),
            "장명": _clean_ws(ch_title),
            "절번호": _clean_ws(current_se_no),
            "절명": _clean_ws(current_se_title),
            "참조번호": _clean_ws(ref_no),
            "조명": _clean_ws(title),
            "조": _clean_ws(article_id),
            "항": str(hang),
            "호": str(ho),
            "목": str(mok),
            "내용": _clean_ws(content),
        }

    def _emit_article_block(jo_div: Tag, trailing_jotag: Optional[str] = None) -> None:
        nonlocal addendum_unnamed_seq

        # 1) div#jo의 직속 자식들을 '선두 인라인 노드'와 '하위 블록 노드(div#hang/ho/mok/기타 div)'로 분리
        lead_nodes = []
        block_nodes: List[Tag] = []
        seen_block = False
        for child in jo_div.children:
            if isinstance(child, Tag) and child.name == "div":
                seen_block = True
                block_nodes.append(child)
            elif not seen_block:
                lead_nodes.append(child)
            else:
                # 드물게 block div 뒤에 텍스트/인라인 태그가 남은 경우 보존
                if isinstance(child, NavigableString) and not str(child).strip():
                    continue
                if isinstance(child, Tag) and child.name in ("br", "img", "script", "style"):
                    continue
                block_nodes.append(child)  # type: ignore[arg-type]

        # 선두 텍스트(줄바꿈 보존해서 inline 부칙 항 분할에도 대응)
        lead_raw_nl = _render_inline_and_tables(
            lead_nodes,
            source_ref_no="",
            is_addendum=in_addendum,
            tables_out=[],   # ref_no 확정 후 아래서 정확히 수집
            links_out=[],
            table_counter=[table_counter[0]],
            preserve_newlines=True,
        )
        lead_flat = _clean_ws(lead_raw_nl)

        article_id, title, body_flat, is_deleted = _split_article_header(lead_flat)
        if not article_id:
            if not in_addendum:
                # 본칙인데 조 번호 없는 설명 문단이면 직전 행에 병합하거나 무시
                if rows_raw and lead_flat:
                    rows_raw[-1]["내용"] = _clean_ws(rows_raw[-1]["내용"] + " " + lead_flat)
                return
            # 부칙 단일조문 (예: '이 규정은 2026년 9월 14일부터 시행한다.' 또는 '① (시행일) ...')
            addendum_unnamed_seq += 1
            article_id = f"제{addendum_unnamed_seq}조"
            title = "부칙"
            body_flat = lead_flat

        # 이제 article_id가 확정되었으므로 lead_nodes의 표/링크를 정확한 ref_no로 수집
        initial_hang_match = _HANG_START_RE.match(body_flat)
        lead_ref_no = f"{article_id}제{initial_hang_match.group(1)}항" if initial_hang_match else article_id
        _render_inline_and_tables(
            lead_nodes,
            source_ref_no=lead_ref_no,
            is_addendum=in_addendum,
            tables_out=tables_out,
            links_out=links_out,
            table_counter=table_counter,
            preserve_newlines=False,
        )

        article_rows: List[Dict[str, str]] = []

        if is_deleted:
            content = body_flat
            if trailing_jotag and trailing_jotag not in content:
                content = _clean_ws(f"{content} {trailing_jotag}")
            article_rows.append(_make_row(article_id, "삭제", "0", "0", "0", content, article_id))
            rows_raw.extend(article_rows)
            return

        current_hang = "0"
        current_ho = "0"

        # 2) 선두 본문 처리 (block_nodes가 없고 본문에 ① ② ③이 인라인 나열된 부칙/조문도 분리)
        if body_flat:
            if not block_nodes and _HANG_START_RE.match(body_flat):
                # lead_raw_nl에서 헤더 제거 후 줄바꿈 기반 또는 원문자 기반 항 분할
                _, _, body_nl, _ = _split_article_header(lead_raw_nl)
                inline_hangs = list(re.finditer(rf"(?:^|\s)([{_CIRCLED_CHARS}])(?=\s|\(|$)", body_nl))
                if len(inline_hangs) >= 2 and inline_hangs[0].start() <= 2:
                    for idx_h, hm in enumerate(inline_hangs):
                        h_char = hm.group(1)
                        st = hm.start(1)
                        ed = inline_hangs[idx_h + 1].start(1) if idx_h + 1 < len(inline_hangs) else len(body_nl)
                        seg = _clean_ws(body_nl[st:ed])
                        current_hang = h_char
                        current_ho = "0"
                        article_rows.append(
                            _make_row(article_id, title, current_hang, "0", "0", seg, f"{article_id}제{current_hang}항")
                        )
                else:
                    h_char = initial_hang_match.group(1)  # type: ignore[union-attr]
                    current_hang = h_char
                    current_ho = "0"
                    article_rows.append(
                        _make_row(article_id, title, current_hang, "0", "0", body_flat, f"{article_id}제{current_hang}항")
                    )
            elif initial_hang_match:
                h_char = initial_hang_match.group(1)
                current_hang = h_char
                current_ho = "0"
                article_rows.append(
                    _make_row(article_id, title, current_hang, "0", "0", body_flat, f"{article_id}제{current_hang}항")
                )
            else:
                article_rows.append(
                    _make_row(article_id, title, "0", "0", "0", body_flat, article_id)
                )

        # 3) 하위 블록 노드(div#hang, div#ho, div#mok, 표/기타 블록) 처리 (중첩 구조도 재귀 지원)
        def _process_block(blk) -> None:
            nonlocal current_hang, current_ho

            if isinstance(blk, NavigableString):
                extra_txt = _clean_ws(str(blk))
                if extra_txt and article_rows:
                    article_rows[-1]["내용"] = _clean_ws(article_rows[-1]["내용"] + " " + extra_txt)
                return

            if not isinstance(blk, Tag):
                return

            bid = (blk.get("id") or "").strip().lower()

            # 내부에 중첩된 #hang/#ho/#mok 자식이 있는지 분리
            own_children = []
            nested_blocks: List[Tag] = []
            for ch in blk.children:
                if isinstance(ch, Tag) and ch.name == "div" and (ch.get("id") or "").strip().lower() in _BLOCK_CLAUSE_IDS:
                    nested_blocks.append(ch)
                else:
                    own_children.append(ch)

            if bid == "hang":
                # 항 번호 미리 판별
                preview = _clean_ws("".join(
                    c.get_text(" ") if isinstance(c, Tag) and c.name != "table" else (str(c) if isinstance(c, NavigableString) else "")
                    for c in own_children
                ))
                m_h = _HANG_START_RE.match(preview)
                if m_h:
                    current_hang = m_h.group(1)
                current_ho = "0"
                ref_no = f"{article_id}제{current_hang}항" if current_hang != "0" else article_id
                txt = _render_inline_and_tables(
                    own_children, ref_no, in_addendum, tables_out, links_out, table_counter
                )
                if txt:
                    article_rows.append(_make_row(article_id, title, current_hang, "0", "0", txt, ref_no))
                for nb in nested_blocks:
                    _process_block(nb)
                return

            if bid == "ho":
                preview = _clean_ws("".join(
                    c.get_text(" ") if isinstance(c, Tag) and c.name != "table" else (str(c) if isinstance(c, NavigableString) else "")
                    for c in own_children
                ))
                m_ho = _HO_START_RE.match(preview)
                if m_ho:
                    current_ho = m_ho.group(1)
                base_ref = (
                    f"{article_id}제{current_hang}항{format_ho_ref(current_ho)}"
                    if current_hang != "0"
                    else f"{article_id}{format_ho_ref(current_ho)}"
                ) if current_ho != "0" else (f"{article_id}제{current_hang}항" if current_hang != "0" else article_id)

                txt = _render_inline_and_tables(
                    own_children, base_ref, in_addendum, tables_out, links_out, table_counter
                )
                # 기존 규정_txt_to_csv.py 호환: 호 본문 앞의 '1. ', '2의2. ' 번호 접두 제거
                m_strip = _HO_START_RE.match(txt)
                ho_content = m_strip.group(2).strip() if m_strip else txt
                if ho_content or current_ho != "0":
                    article_rows.append(_make_row(article_id, title, current_hang, current_ho, "0", ho_content, base_ref))
                for nb in nested_blocks:
                    _process_block(nb)
                return

            if bid == "mok":
                preview = _clean_ws("".join(
                    c.get_text(" ") if isinstance(c, Tag) and c.name != "table" else (str(c) if isinstance(c, NavigableString) else "")
                    for c in own_children
                ))
                m_mok = _MOK_START_RE.match(preview)
                mok_char = m_mok.group(1) if m_mok else "0"
                if current_ho != "0":
                    base_ho_ref = (
                        f"{article_id}제{current_hang}항{format_ho_ref(current_ho)}"
                        if current_hang != "0"
                        else f"{article_id}{format_ho_ref(current_ho)}"
                    )
                else:
                    base_ho_ref = f"{article_id}제{current_hang}항" if current_hang != "0" else article_id

                ref_no = f"{base_ho_ref}{mok_char}목" if mok_char != "0" else base_ho_ref
                txt = _render_inline_and_tables(
                    own_children, ref_no, in_addendum, tables_out, links_out, table_counter
                )
                if txt:
                    if mok_char != "0":
                        article_rows.append(_make_row(article_id, title, current_hang, current_ho, mok_char, txt, ref_no))
                    elif article_rows:
                        article_rows[-1]["내용"] = _clean_ws(article_rows[-1]["내용"] + " " + txt)
                    else:
                        article_rows.append(_make_row(article_id, title, current_hang, current_ho, "0", txt, ref_no))
                for nb in nested_blocks:
                    _process_block(nb)
                return

            # 일반 div (표 래퍼, 세목 1), 2), 부연설명 등) -> 직전 조항 행에 자연스럽게 결합
            parent_ref = article_rows[-1]["참조번호"] if article_rows else article_id
            txt = _render_inline_and_tables(
                own_children, parent_ref, in_addendum, tables_out, links_out, table_counter
            )
            if txt:
                if article_rows:
                    article_rows[-1]["내용"] = _clean_ws(article_rows[-1]["내용"] + " " + txt)
                else:
                    article_rows.append(_make_row(article_id, title, current_hang, current_ho, "0", txt, parent_ref))
            for nb in nested_blocks:
                _process_block(nb)

        for blk in block_nodes:
            _process_block(blk)

        # 빈 조문 보호
        if not article_rows:
            article_rows.append(_make_row(article_id, title, "0", "0", "0", "", article_id))

        # 조문 말미 연혁 태그(<div class="jotag">[전문개정 ...]</div>)를 마지막 행에 병합
        if trailing_jotag:
            if trailing_jotag not in article_rows[-1]["내용"]:
                article_rows[-1]["내용"] = _clean_ws(f"{article_rows[-1]['내용']} {trailing_jotag}")

        rows_raw.extend(article_rows)

    # ------------------------------------------------------------------
    # #innerbody 직속 자식 노드 순회 (문서 순서 엄격 보존: 본칙 -> 부칙)
    # ------------------------------------------------------------------
    for child in cont.children:
        if not isinstance(child, Tag):
            continue

        classes = set(child.get("class") or [])
        cid = (child.get("id") or "").strip()

        if child.name == "p":
            txt = _clean_ws(child.get_text(" ", strip=True))
            if not txt:
                continue
            if "pyun" in classes:
                m = _PYUN_RE.match(txt)
                if m:
                    current_pyun_no = m.group(1)
                    current_pyun_title = m.group(2).strip()
                    current_ch_no = ""
                    current_ch_title = ""
                    current_se_no = ""
                    current_se_title = ""
                continue
            if "jang" in classes:
                if txt.startswith("[") and txt.endswith("]"):
                    continue
                m = _JANG_RE.match(txt)
                if m:
                    current_ch_no = m.group(1)
                    current_ch_title = m.group(2).strip()
                    current_se_no = ""
                    current_se_title = ""
                continue
            if "jeol" in classes:
                m = _JEOL_RE.match(txt)
                if m:
                    current_se_no = m.group(1)
                    current_se_title = m.group(2).strip()
                continue
            if "buchik_title" in classes:
                in_addendum = True
                current_ch_no = "부칙"
                current_ch_title = txt
                current_se_no = ""
                current_se_title = ""
                addendum_unnamed_seq = 0
                continue
            continue

        if child.name == "div":
            # 1) 본칙 래퍼 <div id="206125333"> 내부에 <div class="Mjo" id="jo"> + 선택적 <div class="jotag">
            mjo = child.find("div", class_="Mjo", recursive=False)
            if mjo is not None:
                jotag_el = child.find("div", class_="jotag", recursive=False)
                jotag_txt = _clean_ws(jotag_el.get_text(" ", strip=True)) if jotag_el else None
                _emit_article_block(mjo, trailing_jotag=jotag_txt)
                continue

            # 2) 직접 <div class="Mjo" id="jo"> 또는 부칙 <div id="jo">
            if "Mjo" in classes or cid == "jo":
                _emit_article_block(child)
                continue

            # 3) 래퍼 div 안에 중첩된 <div id="jo">가 있는 경우
            nested_jos = child.find_all("div", id="jo")
            if nested_jos:
                jotag_el = child.find("div", class_="jotag", recursive=False)
                jotag_txt = _clean_ws(jotag_el.get_text(" ", strip=True)) if jotag_el else None
                for idx_j, nj in enumerate(nested_jos):
                    _emit_article_block(nj, trailing_jotag=jotag_txt if idx_j == len(nested_jos) - 1 else None)
                continue

            # 4) 부칙/본칙 내 독립 표 래퍼 <div><table>...</table></div>
            if child.find("table") is not None and rows_raw:
                parent_ref = rows_raw[-1]["참조번호"]
                extra = _render_inline_and_tables(
                    [child], parent_ref, in_addendum, tables_out, links_out, table_counter
                )
                if extra:
                    rows_raw[-1]["내용"] = _clean_ws(rows_raw[-1]["내용"] + " " + extra)

    # 링크 중복 제거(동일 조항 내 동일 대상·텍스트)
    dedup_links: List[OfficialLink] = []
    seen_links = set()
    for lk in links_out:
        k = (lk.source_ref_no, lk.is_addendum, lk.target_bookid, lk.target_anchor, lk.link_text)
        if k not in seen_links:
            seen_links.add(k)
            dedup_links.append(lk)

    clauses_df = pd.DataFrame(rows_raw, columns=COLUMNS)
    return ParsedRegulation(
        clauses_df=clauses_df,
        header_meta=header_meta,
        tables=tables_out,
        official_links=dedup_links,
        annexes=annexes,
        source_sha256=source_sha256,
    )
