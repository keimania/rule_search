#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rule.krx.co.kr 직접 파싱 및 전체 과거 연혁 동기화 CLI.

사용 예시:
  # 1. 공개 KRX 규정 카탈로그 및 예상 연혁 수 조회 (DB 쓰기 없음)
  python scripts/crawl_krx.py --list --scope all

  # 2. 특정 규정의 2005년 제정본 ~ 최신본 전체 과거 연혁 수집
  python scripts/crawl_krx.py --reg "유가증권시장 업무규정" --history all

  # 3. 핵심 24개 시장 규정의 전체 과거 연혁을 로컬 SQLite + Supabase에 동기화
  python scripts/crawl_krx.py --scope core --history all

  # 4. KRX 공개 업무규정 전체의 최신본만 일일 증분 동기화
  python scripts/crawl_krx.py --scope market --history latest

  # 5. 전체 연혁을 별도 로컬 아카이브 DB에 저장 (GitHub 100MB 제한 우회)
  python scripts/crawl_krx.py --scope all --history all --target sqlite --db-file regulation_full_history.db
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from modules.krx_client import KRXAccessDeniedError, KRXRuleClient
from modules.krx_sync import sync_krx_regulations
from scripts.sync_regulations import DB_FILE, get_db_url, test_supabase_connection


def main() -> int:
    parser = argparse.ArgumentParser(
        description="rule.krx.co.kr 직접 파싱 및 전체 과거 연혁 동기화 도구",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="rule.krx.co.kr 규정 카탈로그 목록만 출력하고 종료 (DB 쓰기 없음)",
    )
    parser.add_argument(
        "--scope",
        choices=["core", "market", "all"],
        default="core",
        help="수집 범위: core(핵심 24개 시장 규정), market(공개 업무규정+정관 ~90개), all(공개 KRX규정 전체 ~100개)",
    )
    parser.add_argument(
        "--reg",
        action="append",
        dest="regs",
        default=None,
        help="특정 규정명 지정 (복수 지정 가능, 예: --reg '유가증권시장 업무규정' --reg '시장감시규정')",
    )
    parser.add_argument(
        "--all-internal",
        action="store_true",
        help="외부 공개 규정 외 내부 지침·매뉴얼까지 카탈로그에 포함",
    )
    parser.add_argument(
        "--history",
        choices=["all", "latest"],
        default="all",
        help="연혁 수집 깊이: all(제정본~최신본 과거 전체 연혁, 기본값) | latest(최신 1건만)",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="지정 시행일(YYYYMMDD) 이후 연혁만 수집 (예: 20150101)",
    )
    parser.add_argument(
        "--max-revisions",
        type=int,
        default=None,
        help="규정당 최대 최신 N개 연혁만 수집 (미지정 시 전체)",
    )
    parser.add_argument(
        "--include-future",
        action="store_true",
        help="시행예정본(오늘 이후 시행일)도 regulation_history에 포함 (기본: 메타데이터만 기록)",
    )
    parser.add_argument(
        "--upgrade-existing",
        action="store_true",
        help="기존 HWP 기반으로 적재된 (규정, 일자)도 웹 HTML·표·링크 정밀 파싱본으로 업그레이드",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="이미 동기화된 bookid도 강제 재수집 및 덮어쓰기",
    )
    parser.add_argument(
        "--target",
        choices=["both", "sqlite", "supabase"],
        default="both",
        help="적재 대상 DB: both(기본), sqlite, supabase",
    )
    parser.add_argument(
        "--db-file",
        type=str,
        default=DB_FILE,
        help=f"로컬 SQLite DB 경로 (기본: {DB_FILE})",
    )
    parser.add_argument(
        "--db-url",
        type=str,
        default=None,
        help="Supabase PostgreSQL URL (미지정 시 환경변수 또는 .streamlit/secrets.toml 참조)",
    )
    parser.add_argument(
        "--supabase-max-mb",
        type=float,
        default=450.0,
        help="Supabase DB 용량 안전 상한(MB, 기본 450MB, 0=제한 없음)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.12,
        help="요청 간 최소 대기 시간(초, 기본 0.12)",
    )
    parser.add_argument(
        "--no-links",
        action="store_true",
        help="krx_official_links 저장 생략 (DB 용량 절감용)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="진행 로그 최소화",
    )
    args = parser.parse_args()

    client = KRXRuleClient(delay_sec=args.delay)

    if args.list:
        print("🌐 rule.krx.co.kr 규정 카탈로그 조회 중...")
        try:
            catalog = client.fetch_catalog(public_only=not args.all_internal)
        except KRXAccessDeniedError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        filtered = client.filter_catalog(catalog, scope=args.scope, reg_names=args.regs)
        est_revs = sum(c.latest_revcha + 1 for c in filtered)
        print(f"총 카탈로그 {len(catalog)}건 중 조건 일치 {len(filtered)}건 (예상 누적 연혁 ~{est_revs:,}건)\n")
        for idx, c in enumerate(filtered, start=1):
            sched = " [시행예정]" if c.is_scheduled_only else ""
            print(
                f"{idx:3d}. [{c.category_group:<10s}] {c.regulation_name} "
                f"(BOOKID={c.latest_bookid}, OBOOKID={c.obookid}, ~{c.latest_revcha + 1}개 연혁, "
                f"최신시행={c.latest_effective_date or c.raw_startdt}{sched})"
            )
        return 0

    sqlite_path = args.db_file if args.target in ("both", "sqlite") else None
    active_pg_url = None
    if args.target in ("both", "supabase"):
        raw_url = get_db_url(args.db_url)
        if raw_url:
            print("🔌 Supabase PostgreSQL 연결 확인 중...")
            res = test_supabase_connection(raw_url)
            if res["success"]:
                active_pg_url = res["url"]
                print(f"  ✅ Supabase 연결 성공 ({res['host']})")
            else:
                print(f"  ⚠️ Supabase 연결 불가 ({res['error']})")
                if args.target == "supabase":
                    return 1
        elif args.target == "supabase":
            print("❌ SUPABASE_DB_URL이 설정되지 않았습니다.")
            return 1

    print("=" * 72)
    print("🌐 rule.krx.co.kr 직접 파싱 · 과거 연혁 동기화 시작")
    print(f"  • 범위: {args.regs if args.regs else args.scope} | 연혁: {args.history}"
          + (f" | since={args.since}" if args.since else "")
          + (f" | max={args.max_revisions}" if args.max_revisions else ""))
    print(f"  • 대상 SQLite  : {sqlite_path or '(미사용)'}")
    print(f"  • 대상 Supabase: {'활성 (상한 ' + (f'{args.supabase_max_mb:.0f} MB' if args.supabase_max_mb > 0 else '무제한') + ')' if active_pg_url else '(미사용)'}")
    print("=" * 72)

    def _on_progress(ev: dict) -> None:
        if args.quiet:
            return
        if ev.get("phase") == "discover":
            print(f"\n🔎 {ev['message']}")
        elif ev.get("phase") == "sync_revision":
            print(f"  ↳ {ev['message']}")

    try:
        summary = sync_krx_regulations(
            sqlite_path=sqlite_path,
            pg_url=active_pg_url,
            scope=args.scope,
            reg_names=args.regs,
            public_only=not args.all_internal,
            history_mode=args.history,
            since_date=args.since,
            max_revisions=args.max_revisions,
            include_future=args.include_future,
            upgrade_existing=args.upgrade_existing,
            force=args.force,
            store_links=not args.no_links,
            supabase_max_mb=args.supabase_max_mb,
            delay_sec=args.delay,
            client=client,
            progress_cb=_on_progress,
        )
    except KRXAccessDeniedError as exc:
        print(f"\n❌ {exc}", file=sys.stderr)
        return 1

    print("\n" + "=" * 72)
    print(f"✅ rule.krx.co.kr 동기화 완료 ({summary['elapsed_sec']}초)")
    print(f"  • 카탈로그: 전체 {summary['catalog_total']}건 / 대상 {summary['target_regulations']}건")
    print(f"  • 연혁 탐색: 총 {summary['revisions_discovered']:,}건 발견 / {summary['revisions_targeted']:,}건 대상")
    if sqlite_path:
        sq_mb = round(os.path.getsize(sqlite_path) / (1024 * 1024), 2) if os.path.exists(sqlite_path) else 0.0
        print(
            f"  • SQLite ({sqlite_path}, {sq_mb} MB): "
            f"신규 {summary['sqlite_inserted']}건, 갱신 {summary['sqlite_updated']}건, "
            f"건너뜀 {summary['sqlite_skipped']}건 ({summary['sqlite_rows']:,}개 조항)"
        )
    if active_pg_url:
        q_note = " ⚠️ 용량 상한 도달로 중단됨" if summary["pg_quota_stopped"] else ""
        print(
            f"  • Supabase ({summary['pg_size_mb']} MB): "
            f"신규 {summary['pg_inserted']}건, 갱신 {summary['pg_updated']}건, "
            f"건너뜀 {summary['pg_skipped']}건 ({summary['pg_rows']:,}개 조항){q_note}"
        )
    print(f"  • 구조화 추출: HTML 표 {summary['tables_extracted']:,}개 / 공식 참조 링크 {summary['links_extracted']:,}개")
    if summary["errors"]:
        print(f"  • 오류 ({len(summary['errors'])}건):")
        for err in summary["errors"][:10]:
            print(f"      - {err}")
    print("=" * 72)
    return 0 if not summary["errors"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
