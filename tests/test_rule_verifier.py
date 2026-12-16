#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""규정 무결성 정적 형식검증(Phase 2) 단위 테스트."""

import sqlite3
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from modules.krx_sync import ensure_krx_metadata_tables
from modules.rule_verifier import (
    export_verification_to_lean4,
    run_full_verification,
    simulate_amendment_impact,
)


def _build_synthetic_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    ensure_krx_metadata_tables(conn, is_pg=False)
    cur = conn.cursor()

    # 가상의 상위 규정("테스트 업무규정") + 파트너 시행세칙("테스트 업무규정 시행세칙")
    rows = [
        # --- 테스트 업무규정 (20260914) ---
        ("테스트 업무규정", "20260914", "1_제1조_0_0_0", "제1조", "목적",
         "이 규정은 「상법」제522조 및 제530조의2, 법시행령 제176조의5, 7일간의 법 제238조제6항, 벤처기업법 제16조의12에 따른 거래를 정한다."),
        ("테스트 업무규정", "20260914", "1_제2조_0_0_0", "제2조", "정의",
         "이 규정에서 정하는 용어는 제3조에 따르며 필요한 사항은 세칙으로 정한다."),
        ("테스트 업무규정", "20260914", "1_제3조_①_0_0", "제3조제①항", "호가기준",
         "① 회원은 제2조 및 제4조에 따라 호가를 제출한다."),
        ("테스트 업무규정", "20260914", "1_제3조_②_0_0", "제3조제②항", "호가기준",
         "② 삭제 <2024. 1. 1.>"),
        ("테스트 업무규정", "20260914", "1_제4조_0_0_0", "제4조", "가격제한",
         "가격제한폭은 세칙으로 정하는 바에 따른다. 또한 제5조(삭제됨)와 제99조(미존재)와 제3조제2항을 인용한다."),
        ("테스트 업무규정", "20260914", "1_제5조_0_0_0", "제5조", "삭제",
         "제5조 삭제 <2025. 2. 5.>"),
        ("테스트 업무규정", "20260914", "1_제6조_0_0_0", "제6조", "미수임위임",
         "거래소는 필요한 세부 기준을 세칙으로 정한다."),
        # 단일 본문 조 + ② 삭제 관용 (구조 결함 오탐 금지)
        ("테스트 업무규정", "20260914", "1_제7조_0_0_0", "제7조", "단독본문",
         "단독 본문 조항이다. 제1조제1항을 준용한다."),
        ("테스트 업무규정", "20260914", "1_제7조_②_0_0", "제7조제②항", "단독본문",
         "② 삭제 <2023. 5. 1.>"),
        ("테스트 업무규정", "20260914", "부칙_제1조_0_0_0", "제1조", "시행일",
         "이 규정은 2026년 9월 14일부터 시행한다."),

        # --- 테스트 업무규정 시행세칙 (20260914) ---
        ("테스트 업무규정 시행세칙", "20260914", "1_제1조_0_0_0", "제1조", "목적",
         "이 세칙은 규정 제2조 및 제4조의 위임 사항을 정한다."),
        ("테스트 업무규정 시행세칙", "20260914", "1_제2조_0_0_0", "제2조", "고아수임",
         "규정 제5조에 따른 세부 절차는 제1조를 준용한다."),
        ("테스트 업무규정 시행세칙", "20260914", "부칙_제1조_0_0_0", "제1조", "시행일",
         "이 세칙은 2026년 9월 14일부터 시행한다."),
    ]
    cur.executemany(
        "INSERT INTO regulation_history (regulation_name, reg_date, unique_key, ref_no, article_title, content) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )

    # 공식 링크 메타데이터 + 포털 오연결 1건 + 구버전 bookid 1건 시뮬레이션
    cur.execute(
        "INSERT INTO krx_regulation_catalog (obookid, latest_bookid, regulation_name, latest_effective_date) VALUES (?, ?, ?, ?)",
        ("100", "9002", "테스트 업무규정", "20260914"),
    )
    cur.executemany(
        "INSERT INTO krx_revision_metadata (bookid, obookid, regulation_name, effective_date, is_synced) VALUES (?, ?, ?, ?, 1)",
        [
            ("9001", "100", "테스트 업무규정", "20250101"),
            ("9002", "100", "테스트 업무규정", "20260914"),
        ],
    )
    cur.executemany(
        """
        INSERT INTO krx_official_links
        (bookid, regulation_name, reg_date, source_ref_no, is_addendum, target_bookid, target_anchor, link_text, link_type)
        VALUES (?, ?, ?, ?, 0, ?, ?, ?, 'krx_rule')
        """,
        [
            ("9100", "테스트 업무규정 시행세칙", "20260914", "제2조", "9001", "bon5", "제5조"),
            ("9100", "테스트 업무규정 시행세칙", "20260914", "제1조", "9002", "bon88", "제88조"),
        ],
    )
    conn.commit()
    return conn


class TestRuleVerifier(unittest.TestCase):
    def test_all_five_formal_invariants_and_lean4_export(self):
        conn = _build_synthetic_db()
        try:
            rep = run_full_verification(conn)
            s = rep["summary"]
            ref_cats = {(i.category, i.source_reg, i.source_ref, i.target_ref, i.evidence) for i in rep["reference_issues"]}

            # 1) 외부 법령(상법 제522조/제530조의2, 법시행령 제176조의5, 7일간의 법 제238조제6항, 벤처기업법) 오탐 0건
            for bad_ext in ("제522조", "제530조의2", "제176조의5", "제238조제6항", "제16조의12"):
                self.assertFalse(any(bad_ext in i.target_ref for i in rep["reference_issues"]), f"외부 법령 오탐: {bad_ext}")

            # 2) 단일 본문 조의 제1조제1항 관용 표기 오탐 0건
            self.assertFalse(any(i.target_ref == "제1조제1항" for i in rep["reference_issues"]))

            # 3) 삭제 조문, 삭제 항, 미존재 조문 정확 탐지
            self.assertIn(("DELETED_ARTICLE_REF", "테스트 업무규정", "제4조", "제5조", "text"), ref_cats)
            self.assertIn(("MISSING_ARTICLE_REF", "테스트 업무규정", "제4조", "제99조", "text"), ref_cats)
            self.assertIn(("DELETED_SUBCLAUSE_REF", "테스트 업무규정", "제4조", "제3조제2항", "text"), ref_cats)

            # 4) 포털 공식 링크 삭제/미존재 앵커 + 구버전 bookid 정확 탐지
            self.assertIn(("OFFICIAL_LINK_DELETED", "테스트 업무규정 시행세칙", "제2조", "제5조", "official_link"), ref_cats)
            self.assertIn(("OFFICIAL_LINK_MISSING", "테스트 업무규정 시행세칙", "제1조", "제88조", "official_link"), ref_cats)
            self.assertEqual(s["stale_official_links"], 1)

            # 5) 순환 참조 SCC: 제2조(정의) <-> 제3조 -> DEFINITION_CYCLE 탐지
            cyc_types = {c.cycle_type for c in rep["cycles"]}
            self.assertIn("DEFINITION_CYCLE", cyc_types)

            # 6) 위임 커버리지: 제2조(수임), 제4조(수임), 제6조(미수임) -> 2/3 = 66.7%, 고아 수임(제2조->제5조) 1건
            del_res = rep["delegation"]
            self.assertEqual(del_res["total_delegated_articles"], 3)
            self.assertEqual(del_res["implemented_articles"], 2)
            self.assertEqual(del_res["unimplemented_articles"], 1)
            self.assertAlmostEqual(del_res["overall_coverage_pct"], 66.7, places=1)
            self.assertEqual(len(del_res["orphan_implementations"]), 1)

            # 7) 구조 정합성: 단독본문 제7조 + ② 삭제는 정상 관용으로 0건
            self.assertEqual(s["structural_issue_count"], 0)

            # 8) 개정 영향도 시뮬레이션: 제4조 삭제 시 -> 1-hop(제3조, 세칙 제1조) -> 2-hop(제2조, 세칙 제2조)
            imp = simulate_amendment_impact(rep["graph"], "테스트 업무규정", "제4조", max_depth=3)
            self.assertGreaterEqual(imp["direct_count"], 2)
            self.assertGreaterEqual(imp["transitive_count"], 2)

            # 9) Lean 4 형식명세 내보내기: 결함이 있는 '테스트 업무규정' -> counterexample 정리 생성
            lean_bad = export_verification_to_lean4(rep, target_reg="테스트 업무규정")
            self.assertIn("theorem reference_integrity_counterexample_exists", lean_bad)
            self.assertIn("BROKEN EDGE: 제4조 -> 제5조", lean_bad)

            # 결함이 없는 '테스트 업무규정 시행세칙' 내부 엣지 -> 무결성 증명 정리 생성
            lean_ok = export_verification_to_lean4(rep, target_reg="테스트 업무규정 시행세칙")
            self.assertIn("theorem internal_reference_integrity", lean_ok)
            self.assertIn("by\n  decide", lean_ok)
        finally:
            conn.close()

    def test_document_alias_resolution_and_nospace_partner(self):
        """문서 내 '「...」(이하 "약칭"이라 한다)' 심볼 테이블 및 공백 없는 파트너 시행세칙 매칭 검증."""
        conn = sqlite3.connect(":memory:")
        ensure_krx_metadata_tables(conn, is_pg=False)
        cur = conn.cursor()
        rows = [
            ("분쟁조정규정", "20260101", "1_제1조_0_0_0", "제1조", "목적",
             "세부 절차는 세칙으로 정한다."),
            ("분쟁조정규정", "20260101", "1_제10조_0_0_0", "제10조", "조정",
             "조정 기준을 정한다."),
            ("분쟁조정규정시행세칙", "20260101", "1_제1조_0_0_0", "제1조", "목적",
             "이 세칙은 「분쟁조정규정」(이하 \"규정\"이라 한다) 제1조의 시행에 필요한 사항을 정한다."),
            ("분쟁조정 운영지침", "20260101", "1_제1조_0_0_0", "제1조", "목적",
             "이 지침은 「분쟁조정규정」(이하 \"조정규정\"이라 한다)의 운영을 정한다."),
            ("분쟁조정 운영지침", "20260101", "1_제2조_0_0_0", "제2조", "준용",
             "조정규정 제10조를 준용한다."),
        ]
        cur.executemany(
            "INSERT INTO regulation_history (regulation_name, reg_date, unique_key, ref_no, article_title, content) VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        try:
            rep = run_full_verification(conn)
            # '조정규정 제10조'가 '분쟁조정규정 제10조'로 정확히 해석되어 오탐 0건
            self.assertEqual(rep["summary"]["error_count"], 0)
            # '분쟁조정규정' <-> '분쟁조정규정시행세칙' 공백 없는 파트너 매칭 100%
            self.assertEqual(rep["delegation"]["overall_coverage_pct"], 100.0)
            self.assertEqual(len(rep["delegation"]["pair_summaries"]), 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
