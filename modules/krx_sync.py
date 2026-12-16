#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rule.krx.co.kr 직접 파싱 데이터 -> SQLite / Supabase PostgreSQL 동기화 엔진.

설계 원칙:
1. 기존 regulation_history / regulation_uploads 스키마와 100% 하위 호환 유지
   (메뉴 1~8 검색, 신구대조표, 조항 히스토리, 역참조, 시장 비교 무결성 보장)
2. 보조 메타데이터 테이블 4종(krx_regulation_catalog, krx_revision_metadata,
   krx_regulation_tables, krx_official_links)으로 전체 연혁·표·공식 인용·원문 해시 보존
3. 과거 전체 연혁(2005~현재) 증분·재개 가능(resumable) 수집 및 Supabase 용량 안전 가드 지원
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from modules.krx_client import (
    CatalogRegulation,
    KRXRuleClient,
    RevisionEntry,
    normalize_krx_title,
)
from modules.krx_html_parser import ParsedRegulation, parse_krx_regulation_html
from 규정_txt_to_csv import repair_hwp_garbled_text


def _safe_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    try:
        if pd.isna(val):
            return default
    except Exception:
        pass
    s = repair_hwp_garbled_text(str(val)).strip()
    return default if s.lower() == "nan" else s


def build_unique_keys(df: pd.DataFrame) -> List[str]:
    """app.py 및 scripts/sync_regulations.py와 100% 동일한 unique_key 생성기."""
    key_counts: Dict[str, int] = {}
    unique_keys: List[str] = []
    for _, row in df.iterrows():
        ch = _safe_str(row.get("장번호", ""), _safe_str(row.get("구분", ""), "0"))
        jo = _safe_str(row.get("조", ""), "0")
        hang = _safe_str(row.get("항", ""), "0")
        ho = _safe_str(row.get("호", ""), "0")
        mok = _safe_str(row.get("목", ""), "0")
        base_key = f"{ch}_{jo}_{hang}_{ho}_{mok}"
        count = key_counts.get(base_key, 0)
        key_counts[base_key] = count + 1
        ukey = base_key if count == 0 else f"{base_key}_{count}"
        unique_keys.append(ukey)
    return unique_keys


def _now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_krx_metadata_tables(conn: Any, is_pg: bool) -> None:
    """기존 핵심 테이블과 KRX 직접 파싱용 보조 메타데이터 테이블 생성 (PostgreSQL RLS 자동 활성화)."""
    cur = conn.cursor()
    if is_pg:
        cur.execute("""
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
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS regulation_uploads (
                id BIGSERIAL PRIMARY KEY,
                filename TEXT NOT NULL,
                regulation_name TEXT NOT NULL,
                reg_date VARCHAR(8) NOT NULL,
                clause_count INTEGER DEFAULT 0,
                file_size INTEGER DEFAULT 0,
                uploaded_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_regulation_catalog (
                obookid TEXT PRIMARY KEY,
                latest_bookid TEXT,
                regulation_name TEXT NOT NULL,
                raw_title TEXT,
                bookcd TEXT,
                dept_name TEXT,
                sort_key TEXT,
                category_group TEXT,
                latest_revcha INTEGER DEFAULT 0,
                latest_effective_date VARCHAR(8),
                latest_promul_date VARCHAR(8),
                total_revisions INTEGER DEFAULT 0,
                last_checked_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_revision_metadata (
                bookid TEXT PRIMARY KEY,
                obookid TEXT,
                regulation_name TEXT NOT NULL,
                raw_title TEXT,
                revcha INTEGER DEFAULT 0,
                rev_type TEXT,
                effective_date VARCHAR(8),
                raw_effective_date TEXT,
                promul_date VARCHAR(8),
                promul_no TEXT,
                is_scheduled INTEGER DEFAULT 0,
                is_canonical_for_date INTEGER DEFAULT 1,
                source_sha256 TEXT,
                clause_count INTEGER DEFAULT 0,
                table_count INTEGER DEFAULT 0,
                link_count INTEGER DEFAULT 0,
                annex_count INTEGER DEFAULT 0,
                annexes_json TEXT,
                is_synced INTEGER DEFAULT 0,
                synced_at TIMESTAMPTZ
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_regulation_tables (
                id BIGSERIAL PRIMARY KEY,
                bookid TEXT NOT NULL,
                regulation_name TEXT NOT NULL,
                reg_date VARCHAR(8) NOT NULL,
                ref_no TEXT NOT NULL,
                is_addendum INTEGER DEFAULT 0,
                table_index INTEGER NOT NULL,
                headers_json TEXT,
                rows_json TEXT,
                markdown TEXT,
                CONSTRAINT uq_krx_table UNIQUE(bookid, ref_no, is_addendum, table_index)
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_official_links (
                id BIGSERIAL PRIMARY KEY,
                bookid TEXT NOT NULL,
                regulation_name TEXT NOT NULL,
                reg_date VARCHAR(8) NOT NULL,
                source_ref_no TEXT NOT NULL,
                is_addendum INTEGER DEFAULT 0,
                target_bookid TEXT,
                target_anchor TEXT,
                link_text TEXT,
                link_type TEXT
            );
        """)
        for tbl in (
            "regulation_history",
            "regulation_uploads",
            "krx_regulation_catalog",
            "krx_revision_metadata",
            "krx_regulation_tables",
            "krx_official_links",
        ):
            cur.execute(f"ALTER TABLE IF EXISTS public.{tbl} ENABLE ROW LEVEL SECURITY;")
    else:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS regulation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                regulation_name TEXT,
                reg_date TEXT,
                unique_key TEXT,
                ref_no TEXT,
                article_title TEXT,
                content TEXT,
                UNIQUE(regulation_name, reg_date, unique_key)
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS regulation_uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT,
                regulation_name TEXT,
                reg_date TEXT,
                clause_count INTEGER DEFAULT 0,
                file_size INTEGER DEFAULT 0,
                uploaded_at TEXT DEFAULT (datetime('now', 'localtime'))
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_regulation_catalog (
                obookid TEXT PRIMARY KEY,
                latest_bookid TEXT,
                regulation_name TEXT NOT NULL,
                raw_title TEXT,
                bookcd TEXT,
                dept_name TEXT,
                sort_key TEXT,
                category_group TEXT,
                latest_revcha INTEGER DEFAULT 0,
                latest_effective_date TEXT,
                latest_promul_date TEXT,
                total_revisions INTEGER DEFAULT 0,
                last_checked_at TEXT
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_revision_metadata (
                bookid TEXT PRIMARY KEY,
                obookid TEXT,
                regulation_name TEXT NOT NULL,
                raw_title TEXT,
                revcha INTEGER DEFAULT 0,
                rev_type TEXT,
                effective_date TEXT,
                raw_effective_date TEXT,
                promul_date TEXT,
                promul_no TEXT,
                is_scheduled INTEGER DEFAULT 0,
                is_canonical_for_date INTEGER DEFAULT 1,
                source_sha256 TEXT,
                clause_count INTEGER DEFAULT 0,
                table_count INTEGER DEFAULT 0,
                link_count INTEGER DEFAULT 0,
                annex_count INTEGER DEFAULT 0,
                annexes_json TEXT,
                is_synced INTEGER DEFAULT 0,
                synced_at TEXT
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_regulation_tables (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bookid TEXT NOT NULL,
                regulation_name TEXT NOT NULL,
                reg_date TEXT NOT NULL,
                ref_no TEXT NOT NULL,
                is_addendum INTEGER DEFAULT 0,
                table_index INTEGER NOT NULL,
                headers_json TEXT,
                rows_json TEXT,
                markdown TEXT,
                UNIQUE(bookid, ref_no, is_addendum, table_index)
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krx_official_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bookid TEXT NOT NULL,
                regulation_name TEXT NOT NULL,
                reg_date TEXT NOT NULL,
                source_ref_no TEXT NOT NULL,
                is_addendum INTEGER DEFAULT 0,
                target_bookid TEXT,
                target_anchor TEXT,
                link_text TEXT,
                link_type TEXT
            );
        """)

    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_reg_name ON regulation_history(regulation_name);",
        "CREATE INDEX IF NOT EXISTS idx_reg_date ON regulation_history(reg_date);",
        "CREATE INDEX IF NOT EXISTS idx_ref_no ON regulation_history(ref_no);",
        "CREATE INDEX IF NOT EXISTS idx_name_date ON regulation_history(regulation_name, reg_date);",
        "CREATE INDEX IF NOT EXISTS idx_uploads_name ON regulation_uploads(regulation_name);",
        "CREATE INDEX IF NOT EXISTS idx_krx_cat_name ON krx_regulation_catalog(regulation_name);",
        "CREATE INDEX IF NOT EXISTS idx_krx_rev_reg ON krx_revision_metadata(regulation_name, effective_date);",
        "CREATE INDEX IF NOT EXISTS idx_krx_rev_obook ON krx_revision_metadata(obookid);",
        "CREATE INDEX IF NOT EXISTS idx_krx_tbl_reg ON krx_regulation_tables(regulation_name, reg_date);",
        "CREATE INDEX IF NOT EXISTS idx_krx_lnk_reg ON krx_official_links(regulation_name, reg_date);",
        "CREATE INDEX IF NOT EXISTS idx_krx_lnk_target ON krx_official_links(target_bookid);",
    ]
    for sql in indexes:
        cur.execute(sql)
    conn.commit()


def get_pg_database_size_mb(conn: Any) -> float:
    """PostgreSQL 현재 데이터베이스 사용량(MB) 반환."""
    cur = conn.cursor()
    cur.execute("SELECT pg_database_size(current_database()) / (1024.0 * 1024.0);")
    row = cur.fetchone()
    return round(float(row[0]), 2) if row and row[0] is not None else 0.0


def _ph(sql: str, is_pg: bool) -> str:
    return sql.replace("?", "%s") if is_pg else sql


def _upsert_catalog_entry(
    conn: Any,
    is_pg: bool,
    entry: CatalogRegulation,
    total_revisions: int,
) -> None:
    cur = conn.cursor()
    now_str = _now_iso()
    if is_pg:
        cur.execute(
            """
            INSERT INTO krx_regulation_catalog (
                obookid, latest_bookid, regulation_name, raw_title, bookcd,
                dept_name, sort_key, category_group, latest_revcha,
                latest_effective_date, latest_promul_date, total_revisions, last_checked_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (obookid) DO UPDATE SET
                latest_bookid = EXCLUDED.latest_bookid,
                regulation_name = EXCLUDED.regulation_name,
                raw_title = EXCLUDED.raw_title,
                bookcd = EXCLUDED.bookcd,
                dept_name = EXCLUDED.dept_name,
                sort_key = EXCLUDED.sort_key,
                category_group = EXCLUDED.category_group,
                latest_revcha = EXCLUDED.latest_revcha,
                latest_effective_date = EXCLUDED.latest_effective_date,
                latest_promul_date = EXCLUDED.latest_promul_date,
                total_revisions = EXCLUDED.total_revisions,
                last_checked_at = NOW();
            """,
            (
                entry.obookid,
                entry.latest_bookid,
                entry.regulation_name,
                entry.raw_title,
                entry.bookcd,
                entry.dept_name,
                entry.sort_key,
                entry.category_group,
                entry.latest_revcha,
                entry.latest_effective_date,
                entry.latest_promul_date,
                total_revisions,
            ),
        )
    else:
        cur.execute(
            """
            INSERT INTO krx_regulation_catalog (
                obookid, latest_bookid, regulation_name, raw_title, bookcd,
                dept_name, sort_key, category_group, latest_revcha,
                latest_effective_date, latest_promul_date, total_revisions, last_checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (obookid) DO UPDATE SET
                latest_bookid = excluded.latest_bookid,
                regulation_name = excluded.regulation_name,
                raw_title = excluded.raw_title,
                bookcd = excluded.bookcd,
                dept_name = excluded.dept_name,
                sort_key = excluded.sort_key,
                category_group = excluded.category_group,
                latest_revcha = excluded.latest_revcha,
                latest_effective_date = excluded.latest_effective_date,
                latest_promul_date = excluded.latest_promul_date,
                total_revisions = excluded.total_revisions,
                last_checked_at = excluded.last_checked_at;
            """,
            (
                entry.obookid,
                entry.latest_bookid,
                entry.regulation_name,
                entry.raw_title,
                entry.bookcd,
                entry.dept_name,
                entry.sort_key,
                entry.category_group,
                entry.latest_revcha,
                entry.latest_effective_date,
                entry.latest_promul_date,
                total_revisions,
                now_str,
            ),
        )


def _upsert_revision_meta(
    conn: Any,
    is_pg: bool,
    rev: RevisionEntry,
    *,
    source_sha256: str = "",
    clause_count: int = 0,
    table_count: int = 0,
    link_count: int = 0,
    annexes_json: str = "[]",
    annex_count: int = 0,
    is_synced: Optional[bool] = None,
) -> None:
    cur = conn.cursor()
    now_str = _now_iso()
    if is_synced is None:
        # 연혁 목록 스캔 단계: 기존 is_synced / source_sha256을 덮어쓰지 않고 기본 정보만 등록/갱신
        if is_pg:
            cur.execute(
                """
                INSERT INTO krx_revision_metadata (
                    bookid, obookid, regulation_name, raw_title, revcha, rev_type,
                    effective_date, raw_effective_date, promul_date, promul_no,
                    is_scheduled, is_canonical_for_date
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (bookid) DO UPDATE SET
                    obookid = EXCLUDED.obookid,
                    regulation_name = EXCLUDED.regulation_name,
                    raw_title = EXCLUDED.raw_title,
                    revcha = EXCLUDED.revcha,
                    rev_type = EXCLUDED.rev_type,
                    effective_date = EXCLUDED.effective_date,
                    raw_effective_date = EXCLUDED.raw_effective_date,
                    promul_date = COALESCE(NULLIF(EXCLUDED.promul_date, ''), krx_revision_metadata.promul_date),
                    promul_no = COALESCE(NULLIF(EXCLUDED.promul_no, ''), krx_revision_metadata.promul_no),
                    is_scheduled = EXCLUDED.is_scheduled,
                    is_canonical_for_date = EXCLUDED.is_canonical_for_date;
                """,
                (
                    rev.bookid, rev.obookid, rev.regulation_name, rev.raw_title,
                    rev.revcha, rev.rev_type, rev.effective_date, rev.raw_effective_date,
                    rev.promul_date, rev.promul_no,
                    1 if rev.is_scheduled else 0,
                    1 if rev.is_canonical_for_date else 0,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO krx_revision_metadata (
                    bookid, obookid, regulation_name, raw_title, revcha, rev_type,
                    effective_date, raw_effective_date, promul_date, promul_no,
                    is_scheduled, is_canonical_for_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (bookid) DO UPDATE SET
                    obookid = excluded.obookid,
                    regulation_name = excluded.regulation_name,
                    raw_title = excluded.raw_title,
                    revcha = excluded.revcha,
                    rev_type = excluded.rev_type,
                    effective_date = excluded.effective_date,
                    raw_effective_date = excluded.raw_effective_date,
                    promul_date = CASE WHEN excluded.promul_date != '' THEN excluded.promul_date ELSE krx_revision_metadata.promul_date END,
                    promul_no = CASE WHEN excluded.promul_no != '' THEN excluded.promul_no ELSE krx_revision_metadata.promul_no END,
                    is_scheduled = excluded.is_scheduled,
                    is_canonical_for_date = excluded.is_canonical_for_date;
                """,
                (
                    rev.bookid, rev.obookid, rev.regulation_name, rev.raw_title,
                    rev.revcha, rev.rev_type, rev.effective_date, rev.raw_effective_date,
                    rev.promul_date, rev.promul_no,
                    1 if rev.is_scheduled else 0,
                    1 if rev.is_canonical_for_date else 0,
                ),
            )
        return

    sync_int = 1 if is_synced else 0
    if is_pg:
        cur.execute(
            """
            INSERT INTO krx_revision_metadata (
                bookid, obookid, regulation_name, raw_title, revcha, rev_type,
                effective_date, raw_effective_date, promul_date, promul_no,
                is_scheduled, is_canonical_for_date, source_sha256,
                clause_count, table_count, link_count, annex_count, annexes_json,
                is_synced, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (bookid) DO UPDATE SET
                obookid = EXCLUDED.obookid,
                regulation_name = EXCLUDED.regulation_name,
                raw_title = EXCLUDED.raw_title,
                revcha = EXCLUDED.revcha,
                rev_type = EXCLUDED.rev_type,
                effective_date = EXCLUDED.effective_date,
                raw_effective_date = EXCLUDED.raw_effective_date,
                promul_date = COALESCE(NULLIF(EXCLUDED.promul_date, ''), krx_revision_metadata.promul_date),
                promul_no = COALESCE(NULLIF(EXCLUDED.promul_no, ''), krx_revision_metadata.promul_no),
                is_scheduled = EXCLUDED.is_scheduled,
                is_canonical_for_date = EXCLUDED.is_canonical_for_date,
                source_sha256 = EXCLUDED.source_sha256,
                clause_count = EXCLUDED.clause_count,
                table_count = EXCLUDED.table_count,
                link_count = EXCLUDED.link_count,
                annex_count = EXCLUDED.annex_count,
                annexes_json = EXCLUDED.annexes_json,
                is_synced = EXCLUDED.is_synced,
                synced_at = NOW();
            """,
            (
                rev.bookid, rev.obookid, rev.regulation_name, rev.raw_title,
                rev.revcha, rev.rev_type, rev.effective_date, rev.raw_effective_date,
                rev.promul_date, rev.promul_no,
                1 if rev.is_scheduled else 0,
                1 if rev.is_canonical_for_date else 0,
                source_sha256, clause_count, table_count, link_count,
                annex_count, annexes_json, sync_int,
            ),
        )
    else:
        cur.execute(
            """
            INSERT INTO krx_revision_metadata (
                bookid, obookid, regulation_name, raw_title, revcha, rev_type,
                effective_date, raw_effective_date, promul_date, promul_no,
                is_scheduled, is_canonical_for_date, source_sha256,
                clause_count, table_count, link_count, annex_count, annexes_json,
                is_synced, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (bookid) DO UPDATE SET
                obookid = excluded.obookid,
                regulation_name = excluded.regulation_name,
                raw_title = excluded.raw_title,
                revcha = excluded.revcha,
                rev_type = excluded.rev_type,
                effective_date = excluded.effective_date,
                raw_effective_date = excluded.raw_effective_date,
                promul_date = CASE WHEN excluded.promul_date != '' THEN excluded.promul_date ELSE krx_revision_metadata.promul_date END,
                promul_no = CASE WHEN excluded.promul_no != '' THEN excluded.promul_no ELSE krx_revision_metadata.promul_no END,
                is_scheduled = excluded.is_scheduled,
                is_canonical_for_date = excluded.is_canonical_for_date,
                source_sha256 = excluded.source_sha256,
                clause_count = excluded.clause_count,
                table_count = excluded.table_count,
                link_count = excluded.link_count,
                annex_count = excluded.annex_count,
                annexes_json = excluded.annexes_json,
                is_synced = excluded.is_synced,
                synced_at = excluded.synced_at;
            """,
            (
                rev.bookid, rev.obookid, rev.regulation_name, rev.raw_title,
                rev.revcha, rev.rev_type, rev.effective_date, rev.raw_effective_date,
                rev.promul_date, rev.promul_no,
                1 if rev.is_scheduled else 0,
                1 if rev.is_canonical_for_date else 0,
                source_sha256, clause_count, table_count, link_count,
                annex_count, annexes_json, sync_int, now_str,
            ),
        )


def _upsert_revision_meta_batch(conn: Any, is_pg: bool, revisions: Sequence[RevisionEntry]) -> None:
    """연혁 메타데이터 일괄 UPSERT (PostgreSQL execute_values / SQLite executemany로 원격 왕복 최소화)."""
    if not revisions:
        return
    rows = [
        (
            rev.bookid, rev.obookid, rev.regulation_name, rev.raw_title,
            rev.revcha, rev.rev_type, rev.effective_date, rev.raw_effective_date,
            rev.promul_date, rev.promul_no,
            1 if rev.is_scheduled else 0,
            1 if rev.is_canonical_for_date else 0,
        )
        for rev in revisions
    ]
    cur = conn.cursor()
    if is_pg:
        cursor_mod = type(cur).__module__ or ""
        if "psycopg2" in cursor_mod:
            from psycopg2.extras import execute_values
            execute_values(
                cur,
                """
                INSERT INTO krx_revision_metadata (
                    bookid, obookid, regulation_name, raw_title, revcha, rev_type,
                    effective_date, raw_effective_date, promul_date, promul_no,
                    is_scheduled, is_canonical_for_date
                ) VALUES %s
                ON CONFLICT (bookid) DO UPDATE SET
                    obookid = EXCLUDED.obookid,
                    regulation_name = EXCLUDED.regulation_name,
                    raw_title = EXCLUDED.raw_title,
                    revcha = EXCLUDED.revcha,
                    rev_type = EXCLUDED.rev_type,
                    effective_date = EXCLUDED.effective_date,
                    raw_effective_date = EXCLUDED.raw_effective_date,
                    promul_date = COALESCE(NULLIF(EXCLUDED.promul_date, ''), krx_revision_metadata.promul_date),
                    promul_no = COALESCE(NULLIF(EXCLUDED.promul_no, ''), krx_revision_metadata.promul_no),
                    is_scheduled = EXCLUDED.is_scheduled,
                    is_canonical_for_date = EXCLUDED.is_canonical_for_date;
                """,
                rows,
                page_size=500,
            )
        else:
            for rev in revisions:
                _upsert_revision_meta(conn, True, rev, is_synced=None)
    else:
        cur.executemany(
            """
            INSERT INTO krx_revision_metadata (
                bookid, obookid, regulation_name, raw_title, revcha, rev_type,
                effective_date, raw_effective_date, promul_date, promul_no,
                is_scheduled, is_canonical_for_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (bookid) DO UPDATE SET
                obookid = excluded.obookid,
                regulation_name = excluded.regulation_name,
                raw_title = excluded.raw_title,
                revcha = excluded.revcha,
                rev_type = excluded.rev_type,
                effective_date = excluded.effective_date,
                raw_effective_date = excluded.raw_effective_date,
                promul_date = CASE WHEN excluded.promul_date != '' THEN excluded.promul_date ELSE krx_revision_metadata.promul_date END,
                promul_no = CASE WHEN excluded.promul_no != '' THEN excluded.promul_no ELSE krx_revision_metadata.promul_no END,
                is_scheduled = excluded.is_scheduled,
                is_canonical_for_date = excluded.is_canonical_for_date;
            """,
            rows,
        )


def _insert_clauses_batch(conn: Any, is_pg: bool, batch: List[Tuple]) -> None:
    if not batch:
        return
    cur = conn.cursor()
    if is_pg:
        cursor_mod = type(cur).__module__ or ""
        if "psycopg2" in cursor_mod:
            from psycopg2.extras import execute_values
            execute_values(
                cur,
                """
                INSERT INTO regulation_history
                (regulation_name, reg_date, unique_key, ref_no, article_title, content)
                VALUES %s
                ON CONFLICT (regulation_name, reg_date, unique_key) DO UPDATE
                SET ref_no = EXCLUDED.ref_no, article_title = EXCLUDED.article_title, content = EXCLUDED.content
                """,
                batch,
                page_size=min(len(batch), 1000),
            )
        else:
            cur.executemany(
                """
                INSERT INTO regulation_history
                (regulation_name, reg_date, unique_key, ref_no, article_title, content)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (regulation_name, reg_date, unique_key) DO UPDATE
                SET ref_no = EXCLUDED.ref_no, article_title = EXCLUDED.article_title, content = EXCLUDED.content
                """,
                batch,
            )
    else:
        cur.executemany(
            """
            INSERT INTO regulation_history
            (regulation_name, reg_date, unique_key, ref_no, article_title, content)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (regulation_name, reg_date, unique_key) DO UPDATE
            SET ref_no = excluded.ref_no, article_title = excluded.article_title, content = excluded.content
            """,
            batch,
        )


def save_parsed_revision(
    conn: Any,
    is_pg: bool,
    rev: RevisionEntry,
    parsed: ParsedRegulation,
    *,
    write_clauses: bool = True,
    overwrite_clauses: bool = False,
    store_links: bool = True,
    html_byte_size: int = 0,
) -> Tuple[str, int]:
    """
    파싱된 단일 개정본을 DB에 저장 (regulation_history + krx_revision_metadata + tables + links).

    Returns:
        (status, inserted_clause_count)
        status: "inserted" | "updated" | "meta_only" | "skipped" | "empty"
    """
    reg_name = normalize_krx_title(rev.regulation_name)
    reg_date = rev.effective_date
    df = parsed.clauses_df

    # 헤더에서 보강된 공포일/공포번호 반영
    if parsed.header_meta.get("promul_date") and not rev.promul_date:
        rev.promul_date = parsed.header_meta["promul_date"]
    if parsed.header_meta.get("promul_no") and not rev.promul_no:
        rev.promul_no = parsed.header_meta["promul_no"]

    annexes_json = json.dumps(
        [
            {
                "title": a.title,
                "pcfilename": a.pcfilename,
                "serverfile": a.serverfile,
                "folder": a.folder,
            }
            for a in parsed.annexes
        ],
        ensure_ascii=False,
    )

    if df.empty:
        _upsert_revision_meta(
            conn, is_pg, rev,
            source_sha256=parsed.source_sha256,
            clause_count=0,
            table_count=len(parsed.tables),
            link_count=len(parsed.official_links),
            annexes_json=annexes_json,
            annex_count=len(parsed.annexes),
            is_synced=False,
        )
        conn.commit()
        return "empty", 0

    cur = conn.cursor()
    status = "meta_only"
    inserted_rows = 0

    if write_clauses and reg_date and len(reg_date) == 8:
        cur.execute(
            _ph("SELECT 1 FROM regulation_history WHERE regulation_name=? AND reg_date=? LIMIT 1", is_pg),
            (reg_name, reg_date),
        )
        exists = cur.fetchone() is not None
        if exists and not overwrite_clauses:
            status = "skipped"
        else:
            df_copy = df.copy()
            df_copy["unique_key"] = build_unique_keys(df_copy)
            batch = [
                (
                    reg_name,
                    reg_date,
                    row["unique_key"],
                    _safe_str(row.get("참조번호", "")),
                    _safe_str(row.get("조명", "")),
                    _safe_str(row.get("내용", "")),
                )
                for _, row in df_copy.iterrows()
            ]
            # 기존 데이터 교체 시 문서 순서(id) 보장을 위해 선삭제 후 순차 삽입
            if exists:
                cur.execute(
                    _ph("DELETE FROM regulation_history WHERE regulation_name=? AND reg_date=?", is_pg),
                    (reg_name, reg_date),
                )
            _insert_clauses_batch(conn, is_pg, batch)
            inserted_rows = len(batch)
            status = "updated" if exists else "inserted"

            # 업로드 로그 기록 (사이드바 최근 적재 이력과 연동)
            try:
                src_label = f"[KRX직접파싱] {reg_name}_{reg_date}_제{rev.revcha}차(bookid:{rev.bookid})"
                cur.execute(
                    _ph(
                        "INSERT INTO regulation_uploads (filename, regulation_name, reg_date, clause_count, file_size) "
                        "VALUES (?, ?, ?, ?, ?)",
                        is_pg,
                    ),
                    (src_label, reg_name, reg_date, inserted_rows, html_byte_size),
                )
            except Exception:
                pass

    # 구조화 HTML 표 저장 (krx_regulation_tables)
    if parsed.tables and reg_date:
        cur.execute(_ph("DELETE FROM krx_regulation_tables WHERE bookid=?", is_pg), (rev.bookid,))
        tbl_batch = [
            (
                rev.bookid,
                reg_name,
                reg_date,
                t.ref_no,
                1 if t.is_addendum else 0,
                t.table_index,
                json.dumps(t.headers, ensure_ascii=False),
                json.dumps(t.rows, ensure_ascii=False),
                t.markdown,
            )
            for t in parsed.tables
        ]
        cur.executemany(
            _ph(
                """
                INSERT INTO krx_regulation_tables
                (bookid, regulation_name, reg_date, ref_no, is_addendum, table_index, headers_json, rows_json, markdown)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                is_pg,
            ),
            tbl_batch,
        )

    # 공식 법령 링크 저장 (krx_official_links)
    if store_links and parsed.official_links and reg_date:
        cur.execute(_ph("DELETE FROM krx_official_links WHERE bookid=?", is_pg), (rev.bookid,))
        lnk_batch = [
            (
                rev.bookid,
                reg_name,
                reg_date,
                lk.source_ref_no,
                1 if lk.is_addendum else 0,
                lk.target_bookid,
                lk.target_anchor,
                lk.link_text,
                lk.link_type,
            )
            for lk in parsed.official_links
        ]
        if is_pg:
            cursor_mod = type(cur).__module__ or ""
            if "psycopg2" in cursor_mod:
                from psycopg2.extras import execute_values
                execute_values(
                    cur,
                    """
                    INSERT INTO krx_official_links
                    (bookid, regulation_name, reg_date, source_ref_no, is_addendum,
                     target_bookid, target_anchor, link_text, link_type)
                    VALUES %s
                    """,
                    lnk_batch,
                    page_size=1000,
                )
            else:
                cur.executemany(
                    """
                    INSERT INTO krx_official_links
                    (bookid, regulation_name, reg_date, source_ref_no, is_addendum,
                     target_bookid, target_anchor, link_text, link_type)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    lnk_batch,
                )
        else:
            cur.executemany(
                """
                INSERT INTO krx_official_links
                (bookid, regulation_name, reg_date, source_ref_no, is_addendum,
                 target_bookid, target_anchor, link_text, link_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                lnk_batch,
            )

    _upsert_revision_meta(
        conn, is_pg, rev,
        source_sha256=parsed.source_sha256,
        clause_count=len(df),
        table_count=len(parsed.tables),
        link_count=len(parsed.official_links),
        annexes_json=annexes_json,
        annex_count=len(parsed.annexes),
        is_synced=(status in ("inserted", "updated", "skipped")),
    )
    conn.commit()
    return status, inserted_rows


def _get_synced_state(conn: Any, is_pg: bool) -> Tuple[set[str], set[Tuple[str, str]]]:
    """이미 동기화된 (synced_bookids, existing_reg_date_pairs) 조회."""
    cur = conn.cursor()
    synced_bookids: set[str] = set()
    existing_pairs: set[Tuple[str, str]] = set()
    try:
        cur.execute("SELECT bookid FROM krx_revision_metadata WHERE is_synced = 1")
        synced_bookids = {str(r[0]) for r in cur.fetchall() if r[0]}
    except Exception:
        pass
    try:
        cur.execute("SELECT DISTINCT regulation_name, reg_date FROM regulation_history")
        existing_pairs = {(str(r[0]), str(r[1])) for r in cur.fetchall() if r[0] and r[1]}
    except Exception:
        pass
    return synced_bookids, existing_pairs


def _select_target_revisions(
    revisions: Sequence[RevisionEntry],
    *,
    history_mode: str = "all",
    since_date: Optional[str] = None,
    max_revisions: Optional[int] = None,
    include_future: bool = False,
) -> List[RevisionEntry]:
    """
    동기화 대상 연혁 필터링:
    - 유효한 8자리 시행일이 있고 동일 시행일 대표본(is_canonical_for_date=True)인 항목 우선 선택
    - include_future=False면 시행예정(오늘 이후 또는 센티널 날짜) 제외
    - history_mode='latest'이면 가장 최신 1건만, 'all'이면 전체 과거 연혁 선택
    """
    candidates = [
        r for r in revisions
        if r.effective_date
        and len(r.effective_date) == 8
        and r.is_canonical_for_date
        and (include_future or not r.is_scheduled)
    ]
    if since_date:
        s_clean = since_date.replace("-", "").replace(".", "").strip()
        candidates = [r for r in candidates if r.effective_date >= s_clean]

    mode = (history_mode or "all").strip().lower()
    if mode == "latest":
        return candidates[:1]
    if max_revisions is not None and max_revisions > 0:
        return candidates[:max_revisions]
    return candidates


def sync_krx_regulations(
    *,
    sqlite_path: Optional[str] = None,
    pg_url: Optional[str] = None,
    pg_conn_factory: Optional[Callable[[], Any]] = None,
    scope: str = "core",
    reg_names: Optional[Sequence[str]] = None,
    public_only: bool = True,
    history_mode: str = "all",
    since_date: Optional[str] = None,
    max_revisions: Optional[int] = None,
    include_future: bool = False,
    upgrade_existing: bool = False,
    force: bool = False,
    store_links: bool = True,
    supabase_max_mb: float = 450.0,
    delay_sec: float = 0.12,
    client: Optional[KRXRuleClient] = None,
    catalog_override: Optional[Sequence[CatalogRegulation]] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    rule.krx.co.kr에서 규정 카탈로그·전체 과거 연혁·본문 HTML·표·공식 링크를 직접 수집해
    SQLite 및/또는 Supabase PostgreSQL에 증분 동기화.
    """
    t0 = time.monotonic()
    krx = client or KRXRuleClient(delay_sec=delay_sec)

    # DB 연결 준비
    sqlite_conn = None
    pg_conn = None
    if sqlite_path:
        sqlite_conn = sqlite3.connect(sqlite_path)
        sqlite_conn.execute("PRAGMA journal_mode=WAL;")
        sqlite_conn.execute("PRAGMA synchronous=NORMAL;")
        ensure_krx_metadata_tables(sqlite_conn, is_pg=False)

    if pg_conn_factory is not None:
        pg_conn = pg_conn_factory()
        ensure_krx_metadata_tables(pg_conn, is_pg=True)
    elif pg_url:
        import psycopg2
        pg_conn = psycopg2.connect(pg_url, connect_timeout=10)
        ensure_krx_metadata_tables(pg_conn, is_pg=True)

    summary: Dict[str, Any] = {
        "catalog_total": 0,
        "target_regulations": 0,
        "revisions_discovered": 0,
        "revisions_targeted": 0,
        "sqlite_inserted": 0,
        "sqlite_updated": 0,
        "sqlite_skipped": 0,
        "sqlite_rows": 0,
        "pg_inserted": 0,
        "pg_updated": 0,
        "pg_skipped": 0,
        "pg_rows": 0,
        "pg_quota_stopped": False,
        "pg_size_mb": 0.0,
        "tables_extracted": 0,
        "links_extracted": 0,
        "errors": [],
        "per_regulation": [],
        "elapsed_sec": 0.0,
    }

    try:
        catalog = list(catalog_override) if catalog_override is not None else krx.fetch_catalog(public_only=public_only)
        summary["catalog_total"] = len(catalog)

        targets = krx.filter_catalog(catalog, scope=scope, reg_names=reg_names)
        summary["target_regulations"] = len(targets)

        # 이미 적재된 상태 캐시 로드
        sq_synced_books, sq_existing_pairs = _get_synced_state(sqlite_conn, False) if sqlite_conn else (set(), set())
        pg_synced_books, pg_existing_pairs = _get_synced_state(pg_conn, True) if pg_conn else (set(), set())

        pg_writes_enabled = pg_conn is not None
        if pg_writes_enabled and supabase_max_mb > 0:
            cur_pg_mb = get_pg_database_size_mb(pg_conn)
            summary["pg_size_mb"] = cur_pg_mb
            if cur_pg_mb >= supabase_max_mb:
                pg_writes_enabled = False
                summary["pg_quota_stopped"] = True

        for reg_idx, cat_entry in enumerate(targets, start=1):
            reg_stat = {
                "regulation_name": cat_entry.regulation_name,
                "obookid": cat_entry.obookid,
                "total_revisions": 0,
                "targeted_revisions": 0,
                "inserted": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            }
            if progress_cb:
                progress_cb({
                    "phase": "discover",
                    "reg_idx": reg_idx,
                    "reg_total": len(targets),
                    "regulation_name": cat_entry.regulation_name,
                    "message": f"[{reg_idx}/{len(targets)}] 연혁 탐색 중: {cat_entry.regulation_name}",
                })

            try:
                revisions, prefetched = krx.fetch_regulation_revisions(cat_entry)
            except Exception as exc:
                err_msg = f"{cat_entry.regulation_name} 연혁 조회 실패: {exc}"
                summary["errors"].append(err_msg)
                reg_stat["errors"] += 1
                summary["per_regulation"].append(reg_stat)
                continue

            reg_stat["total_revisions"] = len(revisions)
            summary["revisions_discovered"] += len(revisions)

            # 카탈로그 및 전체 연혁 메타데이터(미적재분 포함) 일괄 기록
            if sqlite_conn:
                _upsert_catalog_entry(sqlite_conn, False, cat_entry, len(revisions))
                _upsert_revision_meta_batch(sqlite_conn, False, revisions)
                sqlite_conn.commit()
            if pg_writes_enabled and pg_conn:
                _upsert_catalog_entry(pg_conn, True, cat_entry, len(revisions))
                _upsert_revision_meta_batch(pg_conn, True, revisions)
                pg_conn.commit()

            selected = _select_target_revisions(
                revisions,
                history_mode=history_mode,
                since_date=since_date,
                max_revisions=max_revisions,
                include_future=include_future,
            )
            reg_stat["targeted_revisions"] = len(selected)
            summary["revisions_targeted"] += len(selected)

            for rev_idx, rev in enumerate(selected, start=1):
                pair = (rev.regulation_name, rev.effective_date)

                need_sq = False
                if sqlite_conn:
                    if force:
                        need_sq = True
                    elif rev.bookid in sq_synced_books:
                        need_sq = False
                    elif pair in sq_existing_pairs and not upgrade_existing:
                        need_sq = False
                    else:
                        need_sq = True

                need_pg = False
                if pg_writes_enabled and pg_conn:
                    if force:
                        need_pg = True
                    elif rev.bookid in pg_synced_books:
                        need_pg = False
                    elif pair in pg_existing_pairs and not upgrade_existing:
                        need_pg = False
                    else:
                        need_pg = True

                if not need_sq and not need_pg:
                    if sqlite_conn:
                        summary["sqlite_skipped"] += 1
                    if pg_conn:
                        summary["pg_skipped"] += 1
                    reg_stat["skipped"] += 1
                    continue

                if progress_cb:
                    progress_cb({
                        "phase": "sync_revision",
                        "reg_idx": reg_idx,
                        "reg_total": len(targets),
                        "rev_idx": rev_idx,
                        "rev_total": len(selected),
                        "regulation_name": rev.regulation_name,
                        "reg_date": rev.effective_date,
                        "revcha": rev.revcha,
                        "bookid": rev.bookid,
                        "message": (
                            f"[{reg_idx}/{len(targets)}] {rev.regulation_name} "
                            f"({rev_idx}/{len(selected)}: {rev.effective_date} 제{rev.revcha}차)"
                        ),
                    })

                try:
                    if rev.bookid in prefetched:
                        html, sha = prefetched[rev.bookid]
                    else:
                        html, sha = krx.fetch_regulation_html(rev.bookid)
                    parsed = parse_krx_regulation_html(html, source_sha256=sha)
                    html_bytes = len(html.encode("utf-8"))
                    summary["tables_extracted"] += len(parsed.tables)
                    summary["links_extracted"] += len(parsed.official_links)
                except Exception as exc:
                    err_msg = f"{rev.regulation_name} ({rev.effective_date}, bookid={rev.bookid}) 파싱 실패: {exc}"
                    summary["errors"].append(err_msg)
                    reg_stat["errors"] += 1
                    continue

                if need_sq and sqlite_conn:
                    try:
                        st_sq, r_sq = save_parsed_revision(
                            sqlite_conn,
                            False,
                            rev,
                            parsed,
                            write_clauses=True,
                            overwrite_clauses=(force or upgrade_existing),
                            store_links=store_links,
                            html_byte_size=html_bytes,
                        )
                        if st_sq == "inserted":
                            summary["sqlite_inserted"] += 1
                            summary["sqlite_rows"] += r_sq
                            reg_stat["inserted"] += 1
                            sq_synced_books.add(rev.bookid)
                            sq_existing_pairs.add(pair)
                        elif st_sq == "updated":
                            summary["sqlite_updated"] += 1
                            summary["sqlite_rows"] += r_sq
                            reg_stat["updated"] += 1
                            sq_synced_books.add(rev.bookid)
                            sq_existing_pairs.add(pair)
                        else:
                            summary["sqlite_skipped"] += 1
                    except Exception as exc:
                        sqlite_conn.rollback()
                        summary["errors"].append(f"[SQLite] {rev.regulation_name} {rev.effective_date}: {exc}")
                        reg_stat["errors"] += 1

                if need_pg and pg_writes_enabled and pg_conn:
                    # 주기적 Supabase 용량 가드 (매 10건마다 점검)
                    if supabase_max_mb > 0 and (summary["pg_inserted"] + summary["pg_updated"]) % 10 == 0:
                        cur_pg_mb = get_pg_database_size_mb(pg_conn)
                        summary["pg_size_mb"] = cur_pg_mb
                        if cur_pg_mb >= supabase_max_mb:
                            pg_writes_enabled = False
                            summary["pg_quota_stopped"] = True
                            continue
                    try:
                        st_pg, r_pg = save_parsed_revision(
                            pg_conn,
                            True,
                            rev,
                            parsed,
                            write_clauses=True,
                            overwrite_clauses=(force or upgrade_existing),
                            store_links=store_links,
                            html_byte_size=html_bytes,
                        )
                        if st_pg == "inserted":
                            summary["pg_inserted"] += 1
                            summary["pg_rows"] += r_pg
                            if not sqlite_conn:
                                reg_stat["inserted"] += 1
                            pg_synced_books.add(rev.bookid)
                            pg_existing_pairs.add(pair)
                        elif st_pg == "updated":
                            summary["pg_updated"] += 1
                            summary["pg_rows"] += r_pg
                            if not sqlite_conn:
                                reg_stat["updated"] += 1
                            pg_synced_books.add(rev.bookid)
                            pg_existing_pairs.add(pair)
                        else:
                            summary["pg_skipped"] += 1
                    except Exception as exc:
                        pg_conn.rollback()
                        summary["errors"].append(f"[Supabase] {rev.regulation_name} {rev.effective_date}: {exc}")
                        reg_stat["errors"] += 1

            summary["per_regulation"].append(reg_stat)

        if pg_conn:
            try:
                summary["pg_size_mb"] = get_pg_database_size_mb(pg_conn)
            except Exception:
                pass
    finally:
        if sqlite_conn is not None:
            sqlite_conn.close()
        if pg_conn is not None and pg_conn_factory is None:
            pg_conn.close()
        elif pg_conn is not None and pg_conn_factory is not None:
            try:
                pg_conn.close()
            except Exception:
                pass

    summary["elapsed_sec"] = round(time.monotonic() - t0, 2)
    return summary


def sync_single_regulation_history(
    regulation_name: str,
    *,
    conn_factory: Callable[[], Any],
    is_pg: bool,
    history_mode: str = "all",
    since_date: Optional[str] = None,
    max_revisions: Optional[int] = None,
    include_future: bool = False,
    upgrade_existing: bool = False,
    force: bool = False,
    supabase_max_mb: float = 450.0,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Streamlit UI 등에서 단일 규정의 과거 전체 연혁을 활성 DB(Supabase 또는 SQLite)에 즉시 동기화."""
    if is_pg:
        return sync_krx_regulations(
            pg_conn_factory=conn_factory,
            reg_names=[regulation_name],
            public_only=True,
            history_mode=history_mode,
            since_date=since_date,
            max_revisions=max_revisions,
            include_future=include_future,
            upgrade_existing=upgrade_existing,
            force=force,
            supabase_max_mb=supabase_max_mb,
            progress_cb=progress_cb,
        )

    # SQLite 직접 파일 경로 추출 시도 (또는 커넥션 사용)
    conn = conn_factory()
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA database_list;")
        rows = cur.fetchall()
        db_path = rows[0][2] if rows and len(rows[0]) >= 3 else ""
    finally:
        conn.close()

    if not db_path:
        raise RuntimeError("SQLite DB 파일 경로를 확인할 수 없습니다.")

    return sync_krx_regulations(
        sqlite_path=db_path,
        reg_names=[regulation_name],
        public_only=True,
        history_mode=history_mode,
        since_date=since_date,
        max_revisions=max_revisions,
        include_future=include_future,
        upgrade_existing=upgrade_existing,
        force=force,
        progress_cb=progress_cb,
    )


def get_krx_sync_summary(conn: Any) -> Dict[str, Any]:
    """DB에 저장된 KRX 직접 파싱 카탈로그·연혁·표·공식링크 통계 요약 조회."""
    cur = conn.cursor()
    stats = {
        "catalog_count": 0,
        "meta_revisions": 0,
        "synced_revisions": 0,
        "tables_count": 0,
        "links_count": 0,
    }
    queries = [
        ("catalog_count", "SELECT COUNT(*) FROM krx_regulation_catalog"),
        ("meta_revisions", "SELECT COUNT(*) FROM krx_revision_metadata"),
        ("synced_revisions", "SELECT COUNT(*) FROM krx_revision_metadata WHERE is_synced = 1"),
        ("tables_count", "SELECT COUNT(*) FROM krx_regulation_tables"),
        ("links_count", "SELECT COUNT(*) FROM krx_official_links"),
    ]
    for key, q in queries:
        try:
            cur.execute(q)
            row = cur.fetchone()
            stats[key] = int(row[0] or 0) if row else 0
        except Exception:
            stats[key] = 0
    return stats
