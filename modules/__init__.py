# -*- coding: utf-8 -*-
"""KRX 법규서비스(rule.krx.co.kr) 직접 수집·파싱·동기화 패키지."""

from modules.krx_client import KRXRuleClient, CORE_MARKET_REGULATIONS, normalize_krx_title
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

__all__ = [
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
]
