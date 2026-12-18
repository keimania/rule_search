#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
기존 app.py 핵심 검색·분석 기능(메뉴 1~8) 무회귀(Zero-Regression) 검증 테스트.
- 로컬 SQLite DB(regulation_master.db) 기준으로 모든 메뉴의 백엔드 쿼리·비교·역참조 함수가
  오류 없이 정상 결과를 반환하는지 검증합니다.
"""

import datetime
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


class TestAppMenuRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 로컬 SQLite 회귀 검증을 위해 환경변수 SUPABASE_DB_URL 임시 비활성화 없이도
        # get_db_engine()이 동작하지만, CI/오프라인에서도 일관되게 테스트되도록 app 모듈 임포트
        import app
        cls.app = app

    def test_helpers_and_normalization(self):
        a = self.app
        self.assertEqual(a.normalize_article_query("20-2"), "제20조의2")
        self.assertEqual(a.normalize_article_query("2조22항"), "제2조제22항")
        self.assertEqual(a.to_circled_hang("제2조제25항"), "제2조제㉕항")
        self.assertEqual(a.to_arabic_hang("제2조제㉕항"), "제2조제25항")
        self.assertEqual(a.format_date_kr("20260914"), "2026-09-14")
        self.assertTrue(a.is_deleted_clause("삭제", "제34조의2 삭제 <2026. 9. 9.>"))
        self.assertEqual(a.get_parent_clause_refs("제2조제④항제3호"), ["제2조제4항", "제2조"])
        self.assertEqual(a.get_parent_clause_refs("제5조제①항제3호가목"), ["제5조제1항제3호", "제5조제1항", "제5조"])
        self.assertEqual(a.get_parent_clause_refs("제2조제4항제2호의2"), ["제2조제4항", "제2조"])
        self.assertEqual(a.get_parent_clause_refs("제20조의2"), [])
        self.assertIn("제7조제1항 제2호라목", a.get_hang_variants("제7조제①항제2호라목"))

    def test_menu1_through_menu8_queries(self):
        a = self.app
        # DB 통계 및 규정 목록 (메뉴 1)
        stats = a.get_db_stats()
        self.assertGreater(stats["reg_count"], 0)
        self.assertGreater(stats["row_count"], 0)

        m1 = a.get_menu1_summary()
        self.assertFalse(m1.empty)

        reg = "유가증권시장 업무규정"
        dates = a.get_regulation_dates(reg)
        self.assertGreaterEqual(len(dates), 2)

        # 메뉴 2: 개정 히스토리 및 두 개정일 간 신구대조표
        m2 = a.get_menu2_history(reg)
        self.assertFalse(m2.empty)
        diff = a.get_revision_diff(reg, dates[1], dates[0])
        self.assertIn("counts", diff)
        self.assertIn("items", diff)

        # 메뉴 3: 규정 전체 조회 + 본칙/부칙 분리
        m3 = a.get_menu3_full_text(reg, dates[0])
        self.assertFalse(m3.empty)
        self.assertIn("is_addendum", m3.columns)
        self.assertTrue((~m3["is_addendum"]).any())

        # 메뉴 4: 조항 변경 이력 추적
        m4 = a.get_menu4_history(reg, "제20조의2")
        self.assertFalse(m4.empty)
        # 가지조항 경계 보호 검증 ('제20조' 조회 시 '제20조의2' 미포함)
        m4_base = a.get_menu4_history(reg, "제20조")
        self.assertFalse(m4_base.empty)
        self.assertFalse(any("제20조의" in str(r) for r in m4_base["ref_no"]))

        # 메뉴 5: 특정 시점 조항 상세 조회
        m5 = a.get_menu5_detail(reg, dates[0], "제20조의2")
        self.assertFalse(m5.empty)

        # 메뉴 6: 통합 키워드 검색 (AND / OR / NOT)
        m6 = a.get_menu6_keyword_search("전체 규정 (All)", "가격제한폭", latest=True)
        self.assertFalse(m6.empty)

        # 메뉴 7: 조항 인용(역참조) 및 정방향 분석
        m7_date, m7_target_df = a.get_target_article_content(reg, "제20조의2")
        self.assertTrue(bool(m7_date))
        self.assertFalse(m7_target_df.empty)
        m7 = a.get_menu7_reference_analysis(reg, "제20조의2", latest_only=True)
        self.assertIn("internal", m7)
        self.assertIn("partner", m7)
        self.assertIn("external", m7)

        # 메뉴 8: 시장 간 규정 비교
        m8 = a.get_menu8_market_comparison(
            ("유가증권시장 업무규정", "코스닥시장 업무규정"),
            "공매도",
            main_only=True,
        )
        self.assertIn("by_reg", m8)
        self.assertIn("유가증권시장 업무규정", m8["by_reg"])
        self.assertIn("코스닥시장 업무규정", m8["by_reg"])

        # KRX 직접 파싱 및 정적 형식검증(메뉴 9) 통합 확인
        self.assertTrue(a.HAS_KRX_CRAWLER)
        self.assertTrue(a.HAS_RULE_VERIFIER)
        self.assertTrue(a.HAS_FORMAL_ENGINE)
        self.assertIn("9", a.MENU_NAMES)
        self.assertIn("10", a.MENU_NAMES)

        m9 = a.get_menu9_verification_report()
        self.assertIsNotNone(m9)
        self.assertGreaterEqual(m9["summary"]["regulation_count"], 90)
        self.assertGreater(m9["summary"]["text_edges_count"], 7000)
        xlsx_bytes = a.export_verification_report_to_excel(m9)
        self.assertGreater(len(xlsx_bytes), 5000)

        # 핵심 규칙 형식검증(메뉴 10: Z3·Lean 4) 통합 확인
        m10 = a.get_menu10_formal_report()
        self.assertIsNotNone(m10)
        self.assertTrue(m10["tick_size"]["market_equivalence"]["equivalent"])
        self.assertTrue(m10["circuit_breaker"]["all_proved"])
        self.assertTrue(m10["voluntary_delisting"]["all_proved"])
        self.assertTrue(m10["lean4"]["all_verified"])
        xlsx_m10 = a.export_formal_report_to_excel(m10)
        self.assertGreater(len(xlsx_m10), 5000)

    def test_export_db_to_excel_handles_no_id_sqlite_stat_and_types(self):
        import openpyxl
        import pandas as pd

        a = self.app
        # _sanitize_df_for_excel: StringDtype, 제어문자, 32,767자 상한, TIMESTAMPTZ
        long_txt = "가" * 40000
        df = pd.DataFrame({
            "txt": pd.Series(["정상\x00문자", None, long_txt], dtype="string"),
            "ts": pd.to_datetime(["2026-12-18T00:00:00Z", None, "2026-12-18T01:30:00Z"], utc=True),
        })
        clean = a._sanitize_df_for_excel(df)
        self.assertEqual(clean.loc[0, "txt"], "정상문자")
        self.assertEqual(len(clean.loc[2, "txt"]), 32767)
        self.assertIsNone(clean["ts"].dt.tz)
        self.assertEqual(clean.loc[0, "ts"].hour, 9)  # UTC -> KST

        # _sanitize_excel_cell: tz-aware datetime, NaN/Inf, dict, bytes
        dt_utc = datetime.datetime(2026, 12, 18, 0, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(a._sanitize_excel_cell(dt_utc), datetime.datetime(2026, 12, 18, 9, 0))
        self.assertIsNone(a._sanitize_excel_cell(float("nan")))
        self.assertIsNone(a._sanitize_excel_cell(float("inf")))
        self.assertEqual(a._sanitize_excel_cell({"k": "v\x01"}), '{"k": "v\\u0001"}')
        self.assertEqual(a._sanitize_excel_cell(b"abc\x02"), "abc")

        # 임시 SQLite DB: id 없는 테이블(krx_regulation_catalog, krx_revision_metadata, 임의 테이블),
        # 빈 테이블, sqlite_stat1 포함(ANALYZE), 행 분할 경계 검증
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "backup_test.db")
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE krx_regulation_catalog (obookid TEXT PRIMARY KEY, title TEXT)")
            conn.execute("INSERT INTO krx_regulation_catalog VALUES ('2', 'B\x07규정'), ('1', 'A규정')")
            conn.execute("CREATE TABLE krx_revision_metadata (bookid TEXT PRIMARY KEY, revcha INT)")
            conn.execute("INSERT INTO krx_revision_metadata VALUES ('20', 2), ('10', 1)")
            conn.execute("CREATE TABLE custom_no_pk (code TEXT, note TEXT)")
            conn.execute("INSERT INTO custom_no_pk VALUES ('x', 'y')")
            conn.execute("CREATE TABLE empty_table (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("CREATE INDEX idx_custom ON custom_no_pk(code)")
            conn.commit()
            conn.execute("ANALYZE;")  # sqlite_stat1 생성
            conn.close()

            with (
                mock.patch.object(a, "get_connection", side_effect=lambda: sqlite3.connect(db_path)),
                mock.patch.object(a, "is_postgres", return_value=True),  # fallback 시에도 실제 sqlite3 커넥션 감지
            ):
                xlsx_bytes = a.export_db_to_excel(raise_on_error=True)

        self.assertIsInstance(xlsx_bytes, bytes)
        self.assertGreater(len(xlsx_bytes), 0)
        import warnings
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=False)
            try:
                self.assertEqual(
                    wb.sheetnames,
                    ["custom_no_pk", "empty_table", "krx_regulation_catalog", "krx_revision_metadata"],
                )
                cat_rows = list(wb["krx_regulation_catalog"].iter_rows(values_only=True))
                self.assertEqual(cat_rows, [("obookid", "title"), ("1", "A규정"), ("2", "B규정")])
                rev_rows = list(wb["krx_revision_metadata"].iter_rows(values_only=True))
                self.assertEqual(rev_rows, [("bookid", "revcha"), ("10", 1), ("20", 2)])
                empty_rows = list(wb["empty_table"].iter_rows(values_only=True))
                self.assertEqual(empty_rows, [("id", "name")])
            finally:
                wb.close()
        self.assertEqual([w for w in caught if "openpyxl" in (w.filename or "")], [])

        # OOXML 특수문자/공백/희소 NULL/날짜/행 분할/대소문자 시트명 중복 검증
        class _FakePgCursor:
            def __init__(self):
                self.description = None
                self._rows = []

            def execute(self, sql):
                if "information_schema.tables" in sql:
                    self._rows = [("mixed_types",)]
                elif "LIMIT 0" in sql:
                    self.description = [(c,) for c in ("id", "txt", "flag", "num", "dt")]
                    self._rows = []
                else:
                    self._rows = [
                        (1, "  A & B <C>\r\n줄2  ", True, None, dt_utc),
                        (2, None, False, 3.5, datetime.date(2026, 12, 18)),
                        (3, "끝", None, float("nan"), None),
                    ]

            def fetchall(self):
                r, self._rows = self._rows, []
                return r

            def fetchmany(self, n):
                chunk, self._rows = self._rows[:n], self._rows[n:]
                return chunk

        class _FakePgConn:
            def cursor(self):
                return _FakePgCursor()

            def rollback(self):
                pass

            def close(self):
                pass

        with (
            mock.patch.object(a, "get_connection", side_effect=_FakePgConn),
            mock.patch.object(a, "_EXCEL_MAX_DATA_ROWS", 2),
        ):
            pg_xlsx = a.export_db_to_excel(raise_on_error=True)

        wb_pg = openpyxl.load_workbook(io.BytesIO(pg_xlsx), read_only=False)
        try:
            self.assertEqual(wb_pg.sheetnames, ["mixed_types", "mixed_types_2"])
            r1 = list(wb_pg["mixed_types"].iter_rows(values_only=True))
            self.assertEqual(r1[0], ("id", "txt", "flag", "num", "dt"))
            self.assertEqual(r1[1], (1, "  A & B <C>\n줄2  ", True, None, datetime.datetime(2026, 12, 18, 9, 0)))
            self.assertEqual(r1[2], (2, None, False, 3.5, datetime.datetime(2026, 12, 18, 0, 0)))
            r2 = list(wb_pg["mixed_types_2"].iter_rows(values_only=True))
            self.assertEqual(r2, [("id", "txt", "flag", "num", "dt"), (3, "끝", None, None, None)])
        finally:
            wb_pg.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
