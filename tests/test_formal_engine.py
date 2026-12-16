#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Phase 3 핵심 수치·조건 규칙 형식검증(Z3/SMT + Lean 4 커널 증명) 단위·통합 테스트.
"""

import sqlite3
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from modules.formal_engine import (
    KOSDAQ_2022_EQUITY_TICKS,
    KOSPI_2026_EQUITY_TICKS,
    TickBracket,
    evaluate_circuit_breaker,
    evaluate_price_limit,
    evaluate_voluntary_delisting,
    load_tick_brackets_from_db,
    run_phase3_formal_suite,
    semantic_diff_price_limit_z3,
    semantic_diff_tick_z3,
    verify_circuit_breaker_z3,
    verify_lean4_files,
    verify_tick_brackets_z3,
    verify_voluntary_delisting_z3,
)


class TestFormalEnginePhase3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = PROJECT_ROOT / "regulation_master.db"
        cls.conn = sqlite3.connect(str(cls.db_path))

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_01_live_db_tick_bracket_extraction_and_provenance(self):
        kospi_b, kospi_p = load_tick_brackets_from_db(self.conn, "유가증권시장 업무규정 시행세칙", "latest", "equity")
        kosdaq_b, kosdaq_p = load_tick_brackets_from_db(self.conn, "코스닥시장 업무규정 시행세칙", "latest", "equity")
        kosdaq_22, _ = load_tick_brackets_from_db(self.conn, "코스닥시장 업무규정 시행세칙", "20220714", "equity")
        etf_23, _ = load_tick_brackets_from_db(self.conn, "유가증권시장 업무규정 시행세칙", "20230125", "etf_etn")
        etf_26, _ = load_tick_brackets_from_db(self.conn, "유가증권시장 업무규정 시행세칙", "latest", "etf_etn")

        self.assertEqual(len(kospi_b), 7)
        self.assertEqual(len(kosdaq_b), 7)
        self.assertEqual(len(kosdaq_22), 5)
        self.assertEqual(len(etf_23), 1)
        self.assertEqual(len(etf_26), 2)
        self.assertEqual(len(kospi_p["sha256"]), 64)
        self.assertEqual(len(kosdaq_p["sha256"]), 64)

    def test_02_z3_tick_invariants_valid_and_defective_counterexamples(self):
        # 정상 현행 7구간: 4대 불변식 모두 증명
        ok_res = verify_tick_brackets_z3(KOSPI_2026_EQUITY_TICKS)
        self.assertTrue(ok_res["all_proved"])

        # 결함 1: 공백(Gap) 주입 -> Z3가 정확히 4900~4999원 반례 합성
        gap_bks = list(KOSPI_2026_EQUITY_TICKS)
        gap_bks[1] = TickBracket(2000, 4900, 5, "gap_test")
        gap_res = verify_tick_brackets_z3(gap_bks)
        self.assertFalse(gap_res["all_proved"])
        cov = next(p for p in gap_res["properties"] if "완전성" in p["name"])
        self.assertFalse(cov["proved"])
        self.assertIsNotNone(cov["counterexample"])

        # 결함 2: 중복(Overlap) 주입 -> Z3가 5000~5499원 중첩 반례 합성
        ov_bks = list(KOSPI_2026_EQUITY_TICKS)
        ov_bks[1] = TickBracket(2000, 5500, 5, "overlap_test")
        ov_res = verify_tick_brackets_z3(ov_bks)
        self.assertFalse(ov_res["all_proved"])
        disj = next(p for p in ov_res["properties"] if "배타성" in p["name"])
        self.assertFalse(disj["proved"])

        # 결함 3: 단조성 위반 주입 -> Z3가 반례 합성
        mono_bks = list(KOSPI_2026_EQUITY_TICKS)
        mono_bks[4] = TickBracket(50000, 200000, 20, "mono_test")
        mono_res = verify_tick_brackets_z3(mono_bks)
        self.assertFalse(mono_res["all_proved"])
        mono = next(p for p in mono_res["properties"] if "단조" in p["name"])
        self.assertFalse(mono["proved"])

    def test_03_z3_tick_equivalence_and_semantic_diffs(self):
        kospi_b, _ = load_tick_brackets_from_db(self.conn, "유가증권시장 업무규정 시행세칙", "latest", "equity")
        kosdaq_b, _ = load_tick_brackets_from_db(self.conn, "코스닥시장 업무규정 시행세칙", "latest", "equity")

        # KOSPI 2026 ≡ KOSDAQ 2026 완전 동치
        eq = semantic_diff_tick_z3(kospi_b, kosdaq_b, "KOSPI", "KOSDAQ")
        self.assertTrue(eq["equivalent"])
        self.assertEqual(len(eq["witnesses"]), 0)

        # KOSDAQ 2022 vs 2026: 정확히 4개 차이 구간 합성
        diff_q = semantic_diff_tick_z3(KOSDAQ_2022_EQUITY_TICKS, kosdaq_b, "KOSDAQ 2022", "KOSDAQ 2026")
        self.assertFalse(diff_q["equivalent"])
        self.assertEqual(len(diff_q["witnesses"]), 4)
        witness_prices = {w["대표 반례 가격"] for w in diff_q["witnesses"]}
        self.assertEqual(witness_prices, {1000, 10000, 200000, 500000})

        # 가격제한폭 포함 관계 및 반례 (기준가 10,000원)
        pl = semantic_diff_price_limit_z3(base_price=10000)
        self.assertTrue(pl["strict_nesting_proved"])
        self.assertEqual(pl["bands"]["2014 (±15%)"], (8500, 11500))
        self.assertEqual(pl["bands"]["2026 일반 (±30%)"], (7000, 13000))
        self.assertEqual(pl["bands"]["2026 신규상장일 (60%~400%)"], (6000, 40000))

        # 단일 호가 판정
        r1 = evaluate_price_limit(10000, 11510, regime="2014_regular")
        r2 = evaluate_price_limit(10000, 11510, regime="2026_regular")
        r3 = evaluate_price_limit(10000, 11505, regime="2026_regular")  # 10원 호가단위 위반
        r4 = evaluate_price_limit(10000, 50000, regime="2026_liquidation")
        self.assertFalse(r1["accepted"])
        self.assertTrue(r2["accepted"])
        self.assertFalse(r3["accepted"])
        self.assertTrue(r4["accepted"])

    def test_04_z3_circuit_breaker_fsm_invariants_and_semantic_diff(self):
        cb = verify_circuit_breaker_z3()
        self.assertTrue(cb["all_proved"])
        self.assertEqual(len(cb["properties"]), 5)
        self.assertEqual(len(cb["semantic_diff_witnesses"]), 3)

        # 8.5% 하락 시 2014 미발동 vs 2026 1단계 중단
        s14 = evaluate_circuit_breaker(
            stage=0, drop_pct=8.5, extra_drop_pct=0.0, duration_sec=60,
            mins_after_open=30, mins_before_close=120, version="2014",
        )
        s26 = evaluate_circuit_breaker(
            stage=0, drop_pct=8.5, extra_drop_pct=0.0, duration_sec=60,
            mins_after_open=30, mins_before_close=120, version="2026",
        )
        self.assertEqual(s14["action_code"], 0)
        self.assertEqual(s26["action_code"], 1)

        # 세칙 제39조② 단서: 장종료 20분 전 3단계 당일종결 발동
        s3_late = evaluate_circuit_breaker(
            stage=2, drop_pct=20.5, extra_drop_pct=1.5, duration_sec=60,
            mins_after_open=300, mins_before_close=20, version="2026",
        )
        self.assertEqual(s3_late["action_code"], 3)

    def test_05_z3_voluntary_delisting_invariants_and_discretion_isolation(self):
        dl = verify_voluntary_delisting_z3()
        self.assertTrue(dl["all_proved"])
        self.assertEqual(len(dl["properties"]), 5)
        self.assertEqual(len(dl["boundary_cases"]), 5)

        # ETN '1년 경과' 엄격 경계: 365일 불가 vs 366일 가능 + 심의면제
        r365 = evaluate_voluntary_delisting(sec_type=5, holding_pct=95.0, listing_days=365)
        r366 = evaluate_voluntary_delisting(sec_type=5, holding_pct=95.0, listing_days=366)
        self.assertFalse(r365["can_apply"])
        self.assertTrue(r366["can_apply"])
        self.assertEqual(r366["review_code"], 1)
        self.assertFalse(r366["is_discretionary_zone"])

        # 일반주권(비-코스닥이전): 제4항제4호 재량 영역으로 정확히 분리
        r_comm = evaluate_voluntary_delisting(sec_type=0, moving_to_kosdaq=False, exchange_discretion_exempt=False)
        self.assertTrue(r_comm["can_apply"])
        self.assertTrue(r_comm["is_discretionary_zone"])
        self.assertEqual(r_comm["review_code"], 2)

    def test_06_lean4_kernel_verification_and_full_suite(self):
        l4 = verify_lean4_files(save_manifest=False)
        self.assertTrue(l4["all_verified"])
        self.assertEqual(l4["total_sorries"], 0)
        self.assertGreaterEqual(l4["total_theorems"], 26)
        self.assertEqual(len(l4["modules"]), 3)
        for m in l4["modules"]:
            self.assertTrue(m["verified"], f"Lean 4 module failed: {m}")
            self.assertEqual(m["sorry_count"], 0)
            self.assertEqual(m["axiom_count"], 0)

        suite = run_phase3_formal_suite(self.conn)
        self.assertTrue(suite["tick_size"]["kospi_2026_verify"]["all_proved"])
        self.assertTrue(suite["tick_size"]["market_equivalence"]["equivalent"])
        self.assertTrue(suite["circuit_breaker"]["all_proved"])
        self.assertTrue(suite["voluntary_delisting"]["all_proved"])
        self.assertTrue(suite["lean4"]["all_verified"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
