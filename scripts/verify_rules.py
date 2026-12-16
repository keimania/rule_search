#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KRX 규정 체계 정적 형식검증(Phase 2) CLI.

사용 예시:
  # 전체 24개 규정 최신본 정적 무결성 일괄 검증
  python scripts/verify_rules.py

  # 특정 규정 중심 결과 출력 + Lean 4 형식명세 내보내기
  python scripts/verify_rules.py --reg "유가증권시장 업무규정" --export-lean krx_verify.lean

  # 개정 사전 영향도 시뮬레이션 (특정 조문 삭제·변경 시 1~3차 연쇄 파급 경로)
  python scripts/verify_rules.py --impact "유가증권시장 업무규정" "제20조의2" --depth 3

  # JSON 감사 리포트 저장 및 CI 엄격 모드 (ERROR 발견 시 비정상 종료)
  python scripts/verify_rules.py --export-json audit_report.json --strict
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from modules.rule_verifier import (
    export_verification_to_lean4,
    run_full_verification,
    simulate_amendment_impact,
)
from scripts.sync_regulations import DB_FILE, get_db_url, test_supabase_connection


def main() -> int:
    parser = argparse.ArgumentParser(description="KRX 규정 체계 정적 형식검증 CLI")
    parser.add_argument("--db-file", type=str, default=DB_FILE, help=f"SQLite DB 파일 경로 (기본: {DB_FILE})")
    parser.add_argument("--supabase", action="store_true", help="로컬 SQLite 대신 Supabase PostgreSQL에 대해 검증 실행")
    parser.add_argument("--db-url", type=str, default=None, help="Supabase PostgreSQL URL 직접 지정")
    parser.add_argument("--reg", type=str, default=None, help="특정 규정 필터 (표시 및 Lean 4 내보내기 대상)")
    parser.add_argument("--impact", nargs=2, metavar=("REG", "ART"), help="개정 영향도 시뮬레이션: 규정명 조항번호")
    parser.add_argument("--depth", type=int, default=3, help="개정 영향도 연쇄 탐색 깊이 (기본: 3)")
    parser.add_argument("--export-json", type=str, default=None, help="검증 결과 JSON 리포트 저장 경로")
    parser.add_argument("--export-lean", type=str, default=None, help="Lean 4 형식명세(.lean) 저장 경로")
    parser.add_argument("--strict", action="store_true", help="ERROR 등급 결함 존재 시 종료 코드 1 반환 (CI 게이트용)")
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
        report = run_full_verification(conn)
    finally:
        conn.close()

    s = report["summary"]
    print("=" * 72)
    print(f"🛡️  KRX 규정 체계 정적 형식검증 리포트 [{db_label}]")
    print("=" * 72)
    print(f"  • 검증 대상     : {s['regulation_count']}개 규정 / 본칙 {s['main_clauses_count']:,}개 조항 "
          f"(활성 조문 {s['active_articles_count']:,} · 삭제 조문 {s['deleted_articles_count']:,})")
    print(f"  • 검사 엣지     : 텍스트 인용 {s['text_edges_count']:,}건 / 포털 공식 링크 {s['official_links_checked']:,}건")
    print(f"  • 참조 오류     : ERROR {s['error_count']}건 (텍스트 {s['text_error_count']} · 포털 공식링크 {s['official_link_error_count']}) "
          f"| WARNING {s['warning_count']}건")
    print(f"  • 구버전 링크   : 포털 구 bookid 참조 {s['stale_official_links']:,}건")
    print(f"  • 순환 참조 SCC : 총 {s['cycle_scc_count']}개 (주의 {s['cycle_warning_count']}개)")
    print(f"  • 위임 정합성   : 전체 커버리지 {s['delegation_coverage_pct']}% (미수임 의심 {s['unimplemented_delegations']}건)")
    print(f"  • 구조 결함     : {s['structural_issue_count']}건")
    print("=" * 72)

    ref_issues = report["reference_issues"]
    if args.reg:
        ref_issues = [i for i in ref_issues if i.source_reg == args.reg or i.target_reg == args.reg]

    err_issues = [i for i in ref_issues if i.severity == "ERROR"]
    if err_issues:
        print(f"\n🚨 참조 무결성 ERROR ({len(err_issues)}건):")
        for idx, i in enumerate(err_issues[:30], start=1):
            print(f"  {idx:2d}. [{i.category}|{i.evidence}] {i.source_reg} {i.source_ref} -> {i.target_reg} {i.target_ref}")
            print(f"      └─ {i.message}")

    warn_cycles = [c for c in report["cycles"] if c.severity == "WARNING"]
    if args.reg:
        warn_cycles = [c for c in warn_cycles if args.reg in c.regulations]
    if warn_cycles:
        print(f"\n🔄 주요 순환 참조 SCC ({len(warn_cycles)}건):")
        for idx, c in enumerate(warn_cycles[:10], start=1):
            print(f"  {idx:2d}. [{c.cycle_type}|len={c.length}] {' → '.join(c.path)}")

    if args.impact:
        imp_reg, imp_art = args.impact
        imp = simulate_amendment_impact(report["graph"], imp_reg, imp_art, max_depth=args.depth)
        print(f"\n💥 개정 영향도 시뮬레이션: [{imp['target_reg']} {imp['target_art']}] (depth <= {args.depth})")
        print(f"  • 직접 영향(1-hop): {imp['direct_count']}건 | 연쇄 영향(2+hop): {imp['transitive_count']}건 "
              f"| 영향 규정 {len(imp['affected_regulations'])}개")
        for r in imp["records"][:20]:
            print(f"    - [hop {r['hop']}|{r['구분']}] {r['파급 경로']}")

    if args.export_lean:
        lean_code = export_verification_to_lean4(report, target_reg=args.reg)
        Path(args.export_lean).write_text(lean_code, encoding="utf-8")
        print(f"\n📐 Lean 4 형식명세 저장 완료: {args.export_lean} ({len(lean_code.splitlines())}줄)")

    if args.export_json:
        payload = {
            "summary": s,
            "reference_issues": [i.to_dict() for i in report["reference_issues"]],
            "stale_official_by_reg": report["stale_official_by_reg"],
            "cycles": [c.to_dict() for c in report["cycles"]],
            "delegation": {
                "overall_coverage_pct": report["delegation"]["overall_coverage_pct"],
                "pair_summaries": report["delegation"]["pair_summaries"],
                "unimplemented": [f.to_dict() for f in report["delegation"]["findings"] if f.status == "UNIMPLEMENTED"],
                "orphan_implementations": [i.to_dict() for i in report["delegation"]["orphan_implementations"]],
            },
            "structural_issues": [i.to_dict() for i in report["structural_issues"]],
        }
        Path(args.export_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"📄 JSON 감사 리포트 저장 완료: {args.export_json}")

    if args.strict and s["error_count"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
