#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KRX 핵심 수치·조건 규칙 형식검증(Phase 3: Z3/SMT + Lean 4 커널 증명) CLI.

사용 예시:
  # SQLite DB 기반 3대 핵심 도메인 Z3/SMT + Lean 4 통합 검증
  python3 scripts/formal_verify.py

  # Supabase PostgreSQL 원문 출처 해시 검증 포함 실행
  python3 scripts/formal_verify.py --supabase

  # Lean 4 커널 증명 재실행 및 formal/proof_manifest.json 갱신 + CI 엄격 게이트
  python3 scripts/formal_verify.py --save-manifest --strict

  # JSON 감사 리포트 저장
  python3 scripts/formal_verify.py --export-json formal_audit.json
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from modules.formal_engine import (
    run_phase3_formal_suite,
    verify_lean4_files,
)
from scripts.sync_regulations import DB_FILE, get_db_url, test_supabase_connection


def _serialize(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize(x) for x in obj]
    return obj


def main() -> int:
    parser = argparse.ArgumentParser(description="KRX 핵심 규칙 형식검증(Phase 3: Z3·Lean 4) CLI")
    parser.add_argument("--db-file", type=str, default=DB_FILE, help=f"SQLite DB 파일 경로 (기본: {DB_FILE})")
    parser.add_argument("--supabase", action="store_true", help="로컬 SQLite 대신 Supabase PostgreSQL 원문으로 검증")
    parser.add_argument("--db-url", type=str, default=None, help="Supabase PostgreSQL URL 직접 지정")
    parser.add_argument("--save-manifest", action="store_true", help="Lean 4 커널 증명 결과를 formal/proof_manifest.json에 저장")
    parser.add_argument("--export-json", type=str, default=None, help="통합 검증 결과 JSON 리포트 저장 경로")
    parser.add_argument("--strict", action="store_true", help="Z3 불변식 또는 Lean 4 증명 실패 시 종료 코드 1 반환 (CI 게이트용)")
    args = parser.parse_args()

    conn = None
    if args.supabase or args.db_url:
        raw_url = get_db_url(args.db_url)
        if not raw_url:
            print("❌ SUPABASE_DB_URL이 설정되지 않았습니다.")
            return 1
        test_res = test_supabase_connection(raw_url)
        if not test_res["success"]:
            print(f"❌ Supabase 연결 실패: {test_res['error']}")
            return 1
        import psycopg2
        conn = psycopg2.connect(test_res["url"], connect_timeout=10)
        db_label = f"Supabase ({test_res['host']})"
    else:
        conn = sqlite3.connect(args.db_file)
        db_label = f"SQLite ({args.db_file})"

    try:
        suite = run_phase3_formal_suite(conn)
        if args.save_manifest:
            suite["lean4"] = verify_lean4_files(save_manifest=True)
    finally:
        conn.close()

    ts = suite["tick_size"]
    cb = suite["circuit_breaker"]
    dl = suite["voluntary_delisting"]
    l4 = suite["lean4"]

    all_z3_ok = (
        ts["kospi_2026_verify"]["all_proved"]
        and ts["kosdaq_2026_verify"]["all_proved"]
        and ts["market_equivalence"]["equivalent"]
        and ts["price_limit_diff"]["strict_nesting_proved"]
        and cb["all_proved"]
        and dl["all_proved"]
    )

    print("=" * 76)
    print(f"🔬 KRX 핵심 규칙 형식검증 리포트 (Phase 3: Z3/SMT + Lean 4) [{db_label}]")
    print("=" * 76)

    print("\n[0] DB 원문 출처(Provenance) SHA-256")
    for k, p in suite["provenance"].items():
        print(f"  • {k:28s}: {p['regulation_name']} (rev {p['reg_date']}, {p['clause_count']}조항) sha256={p['sha256'][:12]}")

    print("\n[1] 도메인 A: 호가가격단위 · 가격제한폭 (Z3 SMT)")
    print(f"  • 유가증권 현행 4대 불변식 ({len(ts['kospi_2026_brackets'])}구간): {'✅ PROVED' if ts['kospi_2026_verify']['all_proved'] else '❌ FAILED'}")
    print(f"  • 코스닥   현행 4대 불변식 ({len(ts['kosdaq_2026_brackets'])}구간): {'✅ PROVED' if ts['kosdaq_2026_verify']['all_proved'] else '❌ FAILED'}")
    print(f"  • 시장 간 완전 동치 증명 (KOSPI ≡ KOSDAQ): {'✅ EQUIVALENT (UNSAT)' if ts['market_equivalence']['equivalent'] else '❌ DIFF'}")
    print(f"  • 코스닥 2022 vs 2026 의미적 신구대조 반례: {len(ts['kosdaq_2022_vs_2026_diff']['witnesses'])}개 구간 차이 검출")
    for w in ts["kosdaq_2022_vs_2026_diff"]["witnesses"]:
        print(f"      - {w['구간']:22s} | 반례 {w['대표 반례 가격']:>9,}원 | {w['변화']} ({w['배수']})")
    print(f"  • ETF/ETN 2023 vs 2026 의미적 신구대조 반례: {len(ts['etf_2023_vs_2026_diff']['witnesses'])}개 구간 차이 검출")
    print(f"  • 가격제한폭 포함 불변식 (±15% ⊂ ±30% ⊂ IPO 60%~400%): {'✅ PROVED' if ts['price_limit_diff']['strict_nesting_proved'] else '❌ FAILED'}")

    print("\n[2] 도메인 B: 서킷브레이커 3단계 FSM (Z3 SMT)")
    print(f"  • 5대 안전성 불변식: {'✅ ALL PROVED' if cb['all_proved'] else '❌ FAILED'} ({cb['elapsed_ms']} ms)")
    for pr in cb["properties"]:
        print(f"      - {'✅' if pr['proved'] else '❌'} {pr['name']}")
    print(f"  • 2014 구규정 vs 2026 현행 의미적 신구대조 반례: {len(cb['semantic_diff_witnesses'])}건")

    print("\n[3] 도메인 C: 자진 상장폐지 & 거래소 재량 영역 분리 (Z3 SMT)")
    print(f"  • 5대 논리 불변식: {'✅ ALL PROVED' if dl['all_proved'] else '❌ FAILED'} ({dl['elapsed_ms']} ms)")
    for pr in dl["properties"]:
        print(f"      - {'✅' if pr['proved'] else '❌'} {pr['name']}")

    print("\n[4] Lean 4 커널 기계 증명서 (Kernel-Checked Certificates)")
    mode_lbl = "실시간 커널 검증" if l4.get("live_kernel_available") else "사전 증명서(manifest) 로드"
    print(f"  • 상태: {'✅ ALL VERIFIED' if l4.get('all_verified') else '❌ FAILED'} ({mode_lbl})")
    print(f"  • 버전: {l4.get('lean_version') or 'N/A'} | 총 정리 {l4.get('total_theorems', 0)}건 | sorry {l4.get('total_sorries', 0)}건")
    for m in l4.get("modules", []):
        print(f"      - {'✅' if m['verified'] else '❌'} {m['module']:24s} | 정리 {m['theorem_count']:2d}건 | sorry {m['sorry_count']} | axiom {m['axiom_count']} | {m['elapsed_ms']} ms")
    print("=" * 76)

    if args.export_json:
        Path(args.export_json).write_text(
            json.dumps(_serialize(suite), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"📄 JSON 형식검증 리포트 저장 완료: {args.export_json}")

    if args.strict and (not all_z3_ok or not l4.get("all_verified")):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
