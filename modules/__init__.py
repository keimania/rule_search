# -*- coding: utf-8 -*-
"""KRX 법규서비스(rule.krx.co.kr) 직접 수집·파싱·동기화 패키지."""

from modules.krx_client import KRXAccessDeniedError, KRXRuleClient, CORE_MARKET_REGULATIONS, normalize_krx_title
from modules.krx_html_parser import parse_krx_regulation_html, ParsedRegulation
from modules.krx_sync import (
    ensure_krx_metadata_tables,
    sync_krx_regulations,
    sync_single_regulation_history,
    get_krx_sync_summary,
)
from modules.rule_verifier import (
    build_regulatory_graph,
    run_full_verification,
    simulate_amendment_impact,
    export_verification_to_lean4,
)
from modules.formal_engine import (
    TickBracket,
    KOSPI_2026_EQUITY_TICKS,
    KOSDAQ_2022_EQUITY_TICKS,
    SECURITY_TYPES,
    REVIEW_OUTCOME_LABELS,
    CB_ACTION_LABELS,
    load_tick_brackets_from_db,
    verify_tick_brackets_z3,
    semantic_diff_tick_z3,
    evaluate_price_limit,
    semantic_diff_price_limit_z3,
    evaluate_circuit_breaker,
    verify_circuit_breaker_z3,
    evaluate_voluntary_delisting,
    verify_voluntary_delisting_z3,
    verify_lean4_files,
    run_phase3_formal_suite,
)

__all__ = [
    "KRXAccessDeniedError",
    "KRXRuleClient",
    "CORE_MARKET_REGULATIONS",
    "normalize_krx_title",
    "parse_krx_regulation_html",
    "ParsedRegulation",
    "ensure_krx_metadata_tables",
    "sync_krx_regulations",
    "sync_single_regulation_history",
    "get_krx_sync_summary",
    "build_regulatory_graph",
    "run_full_verification",
    "simulate_amendment_impact",
    "export_verification_to_lean4",
    "TickBracket",
    "KOSPI_2026_EQUITY_TICKS",
    "KOSDAQ_2022_EQUITY_TICKS",
    "SECURITY_TYPES",
    "REVIEW_OUTCOME_LABELS",
    "CB_ACTION_LABELS",
    "load_tick_brackets_from_db",
    "verify_tick_brackets_z3",
    "semantic_diff_tick_z3",
    "evaluate_price_limit",
    "semantic_diff_price_limit_z3",
    "evaluate_circuit_breaker",
    "verify_circuit_breaker_z3",
    "evaluate_voluntary_delisting",
    "verify_voluntary_delisting_z3",
    "verify_lean4_files",
    "run_phase3_formal_suite",
]
