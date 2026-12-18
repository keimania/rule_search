#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KRX 핵심 수치·조건 규칙 형식검증 엔진 (Phase 3: Rule IR + Z3/SMT + Lean 4 Proof Runner).

실제 DB(regulation_master.db / Supabase)의 조문 원문과 SHA-256 출처 해시에 바인딩된
3대 핵심 KRX 규제 도메인에 대해 수학적 불변식 검증 및 의미적 신구대조(Semantic Diff)를 제공합니다:

1. 호가가격단위 및 호가 가격제한폭
   - 근거: 유가증권시장 업무규정 제20조·제21조 / 시행세칙 제31조·제32조제2항,
           코스닥시장 업무규정 시행세칙 제18조제2항 (2022 vs 2023 vs 2026)
   - DB 원문에서 가격 구간표를 동적 파싱하고, Z3로 완전성(사각지대 0)·배타성(중복 0)·단조성·
     시장 간 동치성(KOSPI ≡ KOSDAQ) 및 개정 전후 의미적 신구대조 반례를 실시간 증명
2. 주식시장 서킷브레이커 3단계 상태기계(FSM)
   - 근거: 유가증권시장 업무규정 제25조 / 시행세칙 제39조 (2014 단일 10% vs 현행 8%·15%·20% 3단계)
   - Z3로 단계 단조성·직행 불가 불변식·장종료 40분전 1·2단계 차단 및 3단계 예외 적용 증명,
     2014 구규정 vs 2026 현행 규정 간 시장 급락 반례 자동 합성
3. 신청에 따른 상장폐지 요건 및 거래소 재량 분리 (Computational Law 패턴)
   - 근거: 유가증권시장 상장규정 제7조 (제1항 원칙·금지, 제2항 '제1항에도 불구하고' ELW/ETN 특례,
           제4항 상장공시위원회 심의 면제 및 제4호 거래소 재량 분리)
   - Z3로 무모순성·엄격 경계(ETN 상장기간 > 365일 vs ≥ 95%, ELW 100% 전부보유)·재량 영역 격리 증명
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import z3
    HAS_Z3 = True
except ImportError:
    z3 = None  # type: ignore[assignment]
    HAS_Z3 = False


PROJECT_ROOT = Path(__file__).resolve().parent.parent
FORMAL_DIR = PROJECT_ROOT / "formal"
PROOF_MANIFEST_PATH = FORMAL_DIR / "proof_manifest.json"


# ----------------------------------------------------------------------
# 1. DB 원문 출처 해시(Provenance) 및 호가가격단위 동적 파서
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class TickBracket:
    """가격 구간 [min_price, max_price) -> tick_size (max_price=None이면 상한 무제한)."""
    min_price: int                  # 이상 (inclusive; 최하단은 1원)
    max_price: Optional[int]        # 미만 (exclusive; 최상단은 None)
    tick_size: int                  # 원
    source_ref: str = ""            # 원문 조항번호

    def label(self) -> str:
        if self.min_price <= 1 and self.max_price is not None:
            return f"{self.max_price:,}원 미만 → {self.tick_size:,}원"
        if self.max_price is None:
            return f"{self.min_price:,}원 이상 → {self.tick_size:,}원"
        return f"{self.min_price:,}원 이상 {self.max_price:,}원 미만 → {self.tick_size:,}원"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def compute_clauses_provenance(
    conn: Any,
    regulation_name: str,
    reg_date: str,
    ref_prefixes: Sequence[str],
) -> Dict[str, Any]:
    """DB에 저장된 실제 근거 조문 원문과 SHA-256 무결성 해시를 추출."""
    is_pg = "sqlite3" not in (type(conn).__module__ or "")
    ph = "%s" if is_pg else "?"
    cur = conn.cursor()

    # 날짜가 'latest'이면 최신 개정일 자동 조회
    eff_date = reg_date
    if reg_date == "latest":
        cur.execute(
            f"SELECT MAX(reg_date) FROM regulation_history WHERE regulation_name = {ph}",
            (regulation_name,),
        )
        r = cur.fetchone()
        eff_date = str(r[0]) if r and r[0] else ""

    if not eff_date:
        return {"regulation_name": regulation_name, "reg_date": "", "clauses": [], "sha256": ""}

    conds = " OR ".join([f"(ref_no = {ph} OR ref_no LIKE {ph})" for _ in ref_prefixes])
    params: List[str] = [regulation_name, eff_date, "부칙_%"]
    for pref in ref_prefixes:
        params.extend([pref, f"{pref}%"])

    cur.execute(
        f"SELECT ref_no, article_title, content FROM regulation_history "
        f"WHERE regulation_name = {ph} AND reg_date = {ph} "
        f"AND unique_key NOT LIKE {ph} AND ({conds}) ORDER BY id",
        params,
    )
    rows = cur.fetchall()
    clauses = [{"ref_no": str(r[0]), "title": str(r[1] or ""), "content": str(r[2] or "")} for r in rows]
    canonical_blob = "\n".join(f"{c['ref_no']}|{c['content']}" for c in clauses)
    sha256_hex = hashlib.sha256(canonical_blob.encode("utf-8")).hexdigest()
    return {
        "regulation_name": regulation_name,
        "reg_date": eff_date,
        "clause_count": len(clauses),
        "clauses": clauses,
        "sha256": sha256_hex,
    }


def _parse_won(num_str: str) -> int:
    return int(re.sub(r"[,원\s]", "", num_str))


def parse_tick_brackets_from_clauses(clauses: Sequence[Dict[str, str]], target_group: str = "equity") -> List[TickBracket]:
    """
    DB 조문 텍스트('1주의 가격이 2,000원 이상 5,000원 미만인 종목 : 5원' 등)에서
    호가가격단위 구간표(Rule IR)를 동적으로 파싱.

    target_group:
      - 'equity': 주권 등 일반 종목 (유가증권 제32조②제1호 가~사목 / 구 제32조②제1~7호 / 코스닥 제18조②제1~7호)
      - 'etf_etn': 상장지수집합투자기구·상장지수증권 (유가증권 제32조②제2호 가~나목 또는 2023-01-25 단서 5원)
      - 'elw': 주식워런트증권 (5원)
    """
    brackets: List[TickBracket] = []
    # 그룹 필터: 유가증권 2026년 구조(제1호 가~사목 vs 제2호 가~나목 vs 제3호) 대응
    has_sub_mok = any("제1호가목" in (c.get("ref_no") or "") for c in clauses)

    if target_group == "etf_etn":
        if has_sub_mok:
            scoped = [c for c in clauses if "제2호" in (c.get("ref_no") or "") and "목" in (c.get("ref_no") or "")]
        else:
            # 2023-01-25 등 구버전: 본문 단서 "다만, 상장지수집합투자기구 ... 경우에는 5원으로 한다"
            for c in clauses:
                txt = c.get("content") or ""
                m_flat = re.search(r"상장지수집합투자기구[^.]*?(\d[\d,]*)\s*원으로\s*한다", txt)
                if m_flat:
                    return [TickBracket(1, None, _parse_won(m_flat.group(1)), c.get("ref_no", ""))]
            return []
    elif target_group == "elw":
        for c in clauses:
            txt = c.get("content") or ""
            if "주식워런트증권" in txt:
                m_elw = re.search(r"(\d[\d,]*)\s*원", txt)
                if m_elw:
                    return [TickBracket(1, None, _parse_won(m_elw.group(1)), c.get("ref_no", ""))]
        return []
    else:
        if has_sub_mok:
            scoped = [c for c in clauses if "제1호" in (c.get("ref_no") or "") and "목" in (c.get("ref_no") or "")]
        else:
            scoped = [c for c in clauses if "호" in (c.get("ref_no") or "") and "목" not in (c.get("ref_no") or "")]

    for c in scoped:
        txt = c.get("content") or ""
        ref = c.get("ref_no") or ""
        m_range = re.search(
            r"(\d[\d,]*)\s*원\s*이상\s*(\d[\d,]*)\s*원\s*미만[^:：]*[:：]\s*(\d[\d,]*)\s*원",
            txt,
        )
        if m_range:
            brackets.append(
                TickBracket(
                    min_price=_parse_won(m_range.group(1)),
                    max_price=_parse_won(m_range.group(2)),
                    tick_size=_parse_won(m_range.group(3)),
                    source_ref=ref,
                )
            )
            continue
        m_under = re.search(r"(\d[\d,]*)\s*원\s*미만[^:：]*[:：]\s*(\d[\d,]*)\s*원", txt)
        if m_under:
            brackets.append(
                TickBracket(
                    min_price=1,
                    max_price=_parse_won(m_under.group(1)),
                    tick_size=_parse_won(m_under.group(2)),
                    source_ref=ref,
                )
            )
            continue
        m_over = re.search(r"(\d[\d,]*)\s*원\s*이상[^:：]*[:：]\s*(\d[\d,]*)\s*원", txt)
        if m_over:
            brackets.append(
                TickBracket(
                    min_price=_parse_won(m_over.group(1)),
                    max_price=None,
                    tick_size=_parse_won(m_over.group(2)),
                    source_ref=ref,
                )
            )

    brackets.sort(key=lambda b: b.min_price)
    return brackets


def load_tick_brackets_from_db(
    conn: Any,
    regulation_name: str,
    reg_date: str = "latest",
    target_group: str = "equity",
) -> Tuple[List[TickBracket], Dict[str, Any]]:
    """DB의 실제 조문에서 호가가격단위 Rule IR과 SHA-256 출처 메타데이터를 함께 로드."""
    ref_pref = ["제32조제②항"] if "유가증권시장" in regulation_name else ["제18조제②항"]
    prov = compute_clauses_provenance(conn, regulation_name, reg_date, ref_pref)
    brackets = parse_tick_brackets_from_clauses(prov["clauses"], target_group=target_group)
    return brackets, prov


# 표준 폴백 구간표 (DB 미연결 단위 테스트/오프라인 참조용)
KOSPI_2026_EQUITY_TICKS: List[TickBracket] = [
    TickBracket(1, 2000, 1, "제32조제②항제1호가목"),
    TickBracket(2000, 5000, 5, "제32조제②항제1호나목"),
    TickBracket(5000, 20000, 10, "제32조제②항제1호다목"),
    TickBracket(20000, 50000, 50, "제32조제②항제1호라목"),
    TickBracket(50000, 200000, 100, "제32조제②항제1호마목"),
    TickBracket(200000, 500000, 500, "제32조제②항제1호바목"),
    TickBracket(500000, None, 1000, "제32조제②항제1호사목"),
]

KOSDAQ_2022_EQUITY_TICKS: List[TickBracket] = [
    TickBracket(1, 1000, 1, "제18조제②항제1호"),
    TickBracket(1000, 5000, 5, "제18조제②항제1호의2"),
    TickBracket(5000, 10000, 10, "제18조제②항제2호"),
    TickBracket(10000, 50000, 50, "제18조제②항제3호"),
    TickBracket(50000, None, 100, "제18조제②항제4호"),
]


# ----------------------------------------------------------------------
# 2. 도메인 A: 호가가격단위 & 가격제한폭 Z3 SMT 검증·의미적 신구대조
# ----------------------------------------------------------------------
def _require_z3() -> None:
    if not HAS_Z3:
        raise RuntimeError("z3-solver 패키지가 설치되어 있지 않습니다. 'pip install z3-solver'를 실행하세요.")


def _z3_in_bracket(p: Any, b: TickBracket) -> Any:
    if b.max_price is None:
        return p >= b.min_price
    return z3.And(p >= b.min_price, p < b.max_price)


def _z3_tick_expr(p: Any, brackets: Sequence[TickBracket]) -> Any:
    """구간표(Rule IR)를 Z3 조건식(ITE)으로 컴파일."""
    expr = z3.IntVal(0)
    for b in reversed(brackets):
        expr = z3.If(_z3_in_bracket(p, b), z3.IntVal(b.tick_size), expr)
    return expr


def evaluate_tick(price: int, brackets: Sequence[TickBracket]) -> int:
    for b in brackets:
        if price >= b.min_price and (b.max_price is None or price < b.max_price):
            return b.tick_size
    return 0


def verify_tick_brackets_z3(brackets: Sequence[TickBracket]) -> Dict[str, Any]:
    """
    Z3 SMT 솔버로 호가가격단위 구간표의 4대 수학적 불변식을 전 가격 구간(∀ p ≥ 1)에서 검증:
    1. 완전성 (Completeness / No Gaps): 사각지대(적용 구간 없는 가격 p ≥ 1) 부재
    2. 배타성 (Disjointness / No Overlaps): 두 구간이 동시에 적용되는 중복 가격 p ≥ 1 부재
    3. 양의 호가단위 (Positivity): ∀ p ≥ 1, tick(p) > 0
    4. 단조 증가성 (Monotonicity): ∀ 1 ≤ p1 ≤ p2, tick(p1) ≤ tick(p2)
    """
    _require_z3()
    t0 = time.monotonic()
    p = z3.Int("price")

    # 1) 완전성: ∃ p ≥ 1 such that NO bracket matches
    s_gap = z3.Solver()
    s_gap.add(p >= 1)
    if brackets:
        s_gap.add(z3.Not(z3.Or(*[_z3_in_bracket(p, b) for b in brackets])))
    gap_sat = s_gap.check()
    gap_ce = int(s_gap.model()[p].as_long()) if gap_sat == z3.sat else None

    # 2) 배타성: ∃ p ≥ 1 matching ≥ 2 brackets
    s_ov = z3.Solver()
    s_ov.add(p >= 1)
    overlap_pairs = []
    for i in range(len(brackets)):
        for j in range(i + 1, len(brackets)):
            overlap_pairs.append(z3.And(_z3_in_bracket(p, brackets[i]), _z3_in_bracket(p, brackets[j])))
    ov_ce = None
    if overlap_pairs:
        s_ov.add(z3.Or(*overlap_pairs))
        if s_ov.check() == z3.sat:
            ov_ce = int(s_ov.model()[p].as_long())

    # 3) 양의 호가단위: ∃ p ≥ 1, tick(p) ≤ 0
    s_pos = z3.Solver()
    s_pos.add(p >= 1, _z3_tick_expr(p, brackets) <= 0)
    pos_ce = int(s_pos.model()[p].as_long()) if s_pos.check() == z3.sat else None

    # 4) 단조성: ∃ 1 ≤ p1 ≤ p2, tick(p1) > tick(p2)
    p1, p2 = z3.Int("p1"), z3.Int("p2")
    s_mono = z3.Solver()
    s_mono.add(p1 >= 1, p2 >= p1, _z3_tick_expr(p1, brackets) > _z3_tick_expr(p2, brackets))
    mono_ce = None
    if s_mono.check() == z3.sat:
        m = s_mono.model()
        mono_ce = (int(m[p1].as_long()), int(m[p2].as_long()))

    properties = [
        {
            "name": "완전성 (No Price Gaps)",
            "formula": "∀ p ≥ 1, ∃ b ∈ Brackets, p ∈ b",
            "proved": gap_ce is None,
            "counterexample": f"사각지대 가격 p = {gap_ce:,}원" if gap_ce is not None else None,
        },
        {
            "name": "배타성 (No Overlapping Brackets)",
            "formula": "∀ p ≥ 1, |{b ∈ Brackets | p ∈ b}| ≤ 1",
            "proved": ov_ce is None,
            "counterexample": f"중복 적용 가격 p = {ov_ce:,}원" if ov_ce is not None else None,
        },
        {
            "name": "양의 호가단위 (Positive Tick)",
            "formula": "∀ p ≥ 1, tick(p) > 0",
            "proved": pos_ce is None,
            "counterexample": f"비양수 호가단위 가격 p = {pos_ce:,}원" if pos_ce is not None else None,
        },
        {
            "name": "단조 증가성 (Monotonicity)",
            "formula": "∀ 1 ≤ p₁ ≤ p₂, tick(p₁) ≤ tick(p₂)",
            "proved": mono_ce is None,
            "counterexample": (
                f"p₁={mono_ce[0]:,}원(틱 {evaluate_tick(mono_ce[0], brackets):,}원) > "
                f"p₂={mono_ce[1]:,}원(틱 {evaluate_tick(mono_ce[1], brackets):,}원)"
                if mono_ce is not None
                else None
            ),
        },
    ]

    return {
        "all_proved": all(pr["proved"] for pr in properties),
        "bracket_count": len(brackets),
        "properties": properties,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
    }


def semantic_diff_tick_z3(
    brackets_old: Sequence[TickBracket],
    brackets_new: Sequence[TickBracket],
    old_label: str = "구규정",
    new_label: str = "신규정",
) -> Dict[str, Any]:
    """
    Z3 SMT로 두 호가가격단위표(개정 전후 또는 유가증권 vs 코스닥)의 수학적 동치성을 판별하고,
    차이가 존재하는 모든 (구 틱, 신 틱) 구간에 대해 정확한 경계 반례 가격을 자동 합성.
    """
    _require_z3()
    t0 = time.monotonic()
    p = z3.Int("price")
    t_old = _z3_tick_expr(p, brackets_old)
    t_new = _z3_tick_expr(p, brackets_new)

    s = z3.Solver()
    s.add(p >= 1, t_old != t_new)

    witnesses: List[Dict[str, Any]] = []
    # 서로 다른 (old_tick, new_tick) 쌍마다 최소·최대 경계 가격을 Z3 Optimize로 정확히 추출
    seen_pairs: List[Tuple[int, int]] = []
    while len(witnesses) < 20 and s.check() == z3.sat:
        m = s.model()
        w_p = int(m[p].as_long())
        ov = evaluate_tick(w_p, brackets_old)
        nv = evaluate_tick(w_p, brackets_new)
        seen_pairs.append((ov, nv))

        # 해당 (ov, nv) 차이 구간의 정확한 최소·최대 가격 탐색 (Z3 Optimize)
        opt_min = z3.Optimize()
        opt_min.add(p >= 1, t_old == ov, t_new == nv)
        h_min = opt_min.minimize(p)
        min_p = int(opt_min.model()[p].as_long()) if opt_min.check() == z3.sat else w_p

        opt_max = z3.Optimize()
        opt_max.add(p >= 1, t_old == ov, t_new == nv)
        h_max = opt_max.maximize(p)
        max_p: Optional[int] = None
        if opt_max.check() == z3.sat:
            up_val = opt_max.upper(h_max)
            if str(up_val) not in ("oo", "inf", "infinity"):
                try:
                    max_p = int(up_val.as_long())
                except Exception:
                    max_p = None

        direction = "축소(세분화)" if nv < ov else "확대"
        range_str = f"{min_p:,}원 ~ {max_p:,}원" if max_p is not None else f"{min_p:,}원 이상"
        witnesses.append({
            "구간": range_str,
            "대표 반례 가격": min_p,
            f"{old_label} 호가단위": ov,
            f"{new_label} 호가단위": nv,
            "변화": direction,
            "배수": f"{nv / ov:.2f}x" if ov > 0 else "-",
        })
        # 이미 찾은 (ov, nv) 조합을 제외하고 다음 차이 구간 탐색
        s.add(z3.Not(z3.And(t_old == ov, t_new == nv)))

    witnesses.sort(key=lambda w: w["대표 반례 가격"])
    return {
        "equivalent": len(witnesses) == 0,
        "old_label": old_label,
        "new_label": new_label,
        "divergence_count": len(witnesses),
        "witnesses": witnesses,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
    }


def evaluate_price_limit(
    base_price: int,
    order_price: int,
    *,
    regime: str = "2026_regular",
    leverage_mult: int = 1,
    brackets: Optional[Sequence[TickBracket]] = None,
) -> Dict[str, Any]:
    """
    유가증권시장 업무규정 제20조 + 시행세칙 제31조 기반 가격제한폭·상하한가·호가 적합성 판정.
    regime:
      - '2014_regular': 2014년 구규정 (±15%)
      - '2026_regular': 현행 일반 종목 (±30%, 레버리지/인버스 ETF·ETN은 × |배율|)
      - '2026_ipo': 현행 신규상장일 특례 (시행세칙 제31조제3항: 하한 -40%[60%], 상한 +300%[400%])
      - '2026_liquidation': 정리매매종목 (제20조제3항: 가격제한 없음)
    """
    bks = list(brackets) if brackets else KOSPI_2026_EQUITY_TICKS
    base_tick = max(1, evaluate_tick(base_price, bks))
    order_tick = max(1, evaluate_tick(order_price, bks))
    min_tick = min((b.tick_size for b in bks), default=1)
    mult = max(1, abs(int(leverage_mult)))

    if regime == "2026_liquidation":
        tick_aligned = (order_price >= min_tick) and (order_price % order_tick == 0)
        return {
            "regime": regime,
            "base_price": base_price,
            "order_price": order_price,
            "base_tick": base_tick,
            "order_tick": order_tick,
            "upper_limit": None,
            "lower_limit": None,
            "in_limit_band": True,
            "tick_aligned": tick_aligned,
            "accepted": order_price > 0 and tick_aligned,
            "reason": "정리매매종목(제20조제3항): 가격제한폭 미적용" + ("" if tick_aligned else f" (호가단위 {order_tick:,}원 불일치)"),
        }

    def _floor_to_tick(raw_num: int, raw_den: int) -> int:
        # floor((raw_num / raw_den) / base_tick) * base_tick
        amt = (raw_num // (raw_den * base_tick)) * base_tick
        return max(min_tick, amt)

    if regime == "2014_regular":
        up_band = _floor_to_tick(base_price * 15 * mult, 100)
        dn_band = up_band
    elif regime == "2026_ipo":
        up_band = _floor_to_tick(base_price * 300, 100)   # +300% (400%)
        dn_band = _floor_to_tick(base_price * 40, 100)    # -40% (60%)
    else:
        up_band = _floor_to_tick(base_price * 30 * mult, 100)
        dn_band = up_band

    upper = base_price + up_band
    lower = max(min_tick, base_price - dn_band)
    in_band = (lower <= order_price <= upper)
    tick_aligned = (order_price % order_tick == 0)
    accepted = in_band and tick_aligned

    if accepted:
        reason = f"유효 호가 (허용범위 {lower:,}원 ~ {upper:,}원, 호가단위 {order_tick:,}원 일치)"
    elif not in_band:
        reason = f"가격제한폭 이탈 (허용범위 {lower:,}원 ~ {upper:,}원, 제출호가 {order_price:,}원)"
    else:
        reason = f"호가가격단위 위반 (제출호가 {order_price:,}원은 {order_tick:,}원 단위가 아님)"

    return {
        "regime": regime,
        "base_price": base_price,
        "order_price": order_price,
        "base_tick": base_tick,
        "order_tick": order_tick,
        "upper_limit": upper,
        "lower_limit": lower,
        "in_limit_band": in_band,
        "tick_aligned": tick_aligned,
        "accepted": accepted,
        "reason": reason,
    }


def semantic_diff_price_limit_z3(base_price: int = 10000) -> Dict[str, Any]:
    """Z3 SMT로 2014년 ±15% vs 현행 ±30% vs 현행 신규상장일(60%~400%) 호가 수용 차이 반례 자동 합성."""
    _require_z3()
    t0 = time.monotonic()
    bks = KOSPI_2026_EQUITY_TICKS
    tick = evaluate_tick(base_price, bks)

    def _band(pct: int) -> int:
        return max(1, ((base_price * pct) // (100 * tick)) * tick)

    up14, dn14 = base_price + _band(15), max(1, base_price - _band(15))
    up26, dn26 = base_price + _band(30), max(1, base_price - _band(30))
    up_ipo, dn_ipo = base_price + _band(300), max(1, base_price - _band(40))

    op = z3.Int("order_price")
    in14 = z3.And(op >= dn14, op <= up14)
    in26 = z3.And(op >= dn26, op <= up26)
    in_ipo = z3.And(op >= dn_ipo, op <= up_ipo)

    # 1) 2014 거부 -> 2026 일반 수용 (상승 방향 최소 반례)
    opt1 = z3.Optimize()
    opt1.add(in26, z3.Not(in14), op > base_price, op % tick == 0)
    opt1.minimize(op)
    w_up = int(opt1.model()[op].as_long()) if opt1.check() == z3.sat else None

    # 2) 2014 거부 -> 2026 일반 수용 (하락 방향 최대 반례)
    opt2 = z3.Optimize()
    opt2.add(in26, z3.Not(in14), op < base_price, op % tick == 0)
    opt2.maximize(op)
    w_dn = int(opt2.model()[op].as_long()) if opt2.check() == z3.sat else None

    # 3) 2026 일반 거부 -> 2026 신규상장일 특례 수용
    opt3 = z3.Optimize()
    opt3.add(in_ipo, z3.Not(in26), op > base_price, op % tick == 0)
    opt3.minimize(op)
    w_ipo = int(opt3.model()[op].as_long()) if opt3.check() == z3.sat else None

    # 불변식: ∀ op, in14(op) → in26(op) ∧ in26(op) → in_ipo(op) (포함 관계 증명)
    s_sub = z3.Solver()
    s_sub.add(z3.Or(z3.And(in14, z3.Not(in26)), z3.And(in26, z3.Not(in_ipo))))
    strict_nesting_proved = (s_sub.check() == z3.unsat)

    return {
        "base_price": base_price,
        "base_tick": tick,
        "bands": {
            "2014 (±15%)": (dn14, up14),
            "2026 일반 (±30%)": (dn26, up26),
            "2026 신규상장일 (60%~400%)": (dn_ipo, up_ipo),
        },
        "strict_nesting_proved": strict_nesting_proved,
        "witnesses": [
            {
                "시나리오": "2014(±15%) 거부 → 2026(±30%) 수용 (상승 경계)",
                "기준가격": base_price,
                "반례 호가": w_up,
                "판정 차이": "2014 거부 / 2026 수용",
            },
            {
                "시나리오": "2014(±15%) 거부 → 2026(±30%) 수용 (하락 경계)",
                "기준가격": base_price,
                "반례 호가": w_dn,
                "판정 차이": "2014 거부 / 2026 수용",
            },
            {
                "시나리오": "2026 일반(±30%) 거부 → 신규상장일 특례(400%) 수용",
                "기준가격": base_price,
                "반례 호가": w_ipo,
                "판정 차이": "일반 거부 / 신규상장일 수용",
            },
        ],
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
    }


# ----------------------------------------------------------------------
# 3. 도메인 B: 주식시장 서킷브레이커 3단계 FSM (유가증권시장 업무규정 제25조 + 세칙 제39조)
# ----------------------------------------------------------------------
# Action 인코딩: 0 = NormalTrading, 1 = Halt20Min(Stage1), 2 = Halt20Min(Stage2), 3 = TerminateDay(Stage3)
CB_ACTION_LABELS = {
    0: "정상 매매거래 유지 (미발동)",
    1: "1단계 발동: 20분간 매매거래중단 후 재개 (규정 제25조①제1호)",
    2: "2단계 발동: 20분간 매매거래중단 후 재개 (규정 제25조①제2호)",
    3: "3단계 발동: 매매거래중단 후 즉시 당일 매매거래 종결 (규정 제25조①제3호)",
}


def _z3_cb_2026_action(stage, drop_bps, extra_drop_bps, dur_sec, mins_open, mins_close):
    """현행(2026) 서킷브레이커 3단계 FSM Z3 인코딩 (규정 제25조 + 세칙 제39조)."""
    trig1 = z3.And(stage == 0, drop_bps >= 800, dur_sec >= 60, mins_open >= 1, mins_close > 40)
    trig2 = z3.And(stage == 1, drop_bps >= 1500, extra_drop_bps >= 100, dur_sec >= 60, mins_close > 40)
    # 세칙 제39조제2항 단서: 3단계는 장종료 40분전 이후에도 적용!
    trig3 = z3.And(stage == 2, drop_bps >= 2000, extra_drop_bps >= 100, dur_sec >= 60)
    return z3.If(trig1, 1, z3.If(trig2, 2, z3.If(trig3, 3, 0)))


def _z3_cb_2014_action(stage, drop_bps, dur_sec, mins_open, mins_close):
    """2014년 구규정 서킷브레이커 Z3 인코딩 (제25조: 10% 이상 하락 1분 지속 시 20분 중단, 1일 1회)."""
    trig1 = z3.And(stage == 0, drop_bps >= 1000, dur_sec >= 60, mins_open >= 1, mins_close > 40)
    return z3.If(trig1, 1, 0)


def evaluate_circuit_breaker(
    *,
    stage: int,
    drop_pct: float,
    extra_drop_pct: float,
    duration_sec: int,
    mins_after_open: int,
    mins_before_close: int,
    version: str = "2026",
) -> Dict[str, Any]:
    """서킷브레이커 단일 시나리오 결정론적 판정."""
    drop_bps = round(drop_pct * 100)
    extra_bps = round(extra_drop_pct * 100)
    if version == "2014":
        if stage == 0 and drop_bps >= 1000 and duration_sec >= 60 and mins_after_open >= 1 and mins_before_close > 40:
            act, nxt = 1, 1
            reason = "2014 구규정 제25조①: 직전일 대비 10% 이상 하락 1분 지속 → 20분 중단"
        else:
            act, nxt = 0, stage
            reason = "2014 구규정 미발동 (1일 1회 10% 이상 · 장종료 40분전 이전 조건 미충족)"
    else:
        if stage == 0 and drop_bps >= 800 and duration_sec >= 60 and mins_after_open >= 1 and mins_before_close > 40:
            act, nxt = 1, 1
            reason = "현행 규정 제25조①제1호 + 세칙 제39조②·④ 충족 → 1단계 20분 매매거래중단"
        elif stage == 1 and drop_bps >= 1500 and extra_bps >= 100 and duration_sec >= 60 and mins_before_close > 40:
            act, nxt = 2, 2
            reason = "현행 규정 제25조①제2호 + 세칙 제39조①제1호(추가 1% 하락)·② 충족 → 2단계 20분 매매거래중단"
        elif stage == 2 and drop_bps >= 2000 and extra_bps >= 100 and duration_sec >= 60:
            act, nxt = 3, 3
            late_note = " (세칙 제39조② 단서: 장종료 40분전 이후 예외 적용)" if mins_before_close <= 40 else ""
            reason = f"현행 규정 제25조①제3호 + 세칙 제39조①제2호 충족 → 3단계 당일 매매거래 즉시 종결{late_note}"
        else:
            act, nxt = 0, stage
            reason = "발동 요건 미충족 (정상 매매거래 유지)"

    return {
        "version": version,
        "action_code": act,
        "action_label": CB_ACTION_LABELS[act],
        "next_stage": nxt,
        "reason": reason,
    }


def verify_circuit_breaker_z3() -> Dict[str, Any]:
    """
    Z3 SMT로 서킷브레이커 3단계 FSM의 5대 안전 불변식 증명 + 2014 vs 2026 의미적 신구대조 반례 생성.
    """
    _require_z3()
    t0 = time.monotonic()

    stage = z3.Int("stage")
    drop_bps = z3.Int("drop_bps")
    extra_bps = z3.Int("extra_drop_bps")
    dur = z3.Int("duration_sec")
    m_open = z3.Int("mins_after_open")
    m_close = z3.Int("mins_before_close")

    domain = z3.And(stage >= 0, stage <= 3, drop_bps >= 0, drop_bps <= 10000, extra_bps >= 0, extra_bps <= 10000, dur >= 0, m_open >= 0, m_close >= 0)
    act26 = _z3_cb_2026_action(stage, drop_bps, extra_bps, dur, m_open, m_close)
    act14 = _z3_cb_2014_action(stage, drop_bps, dur, m_open, m_close)
    next_stage = z3.If(act26 == 0, stage, act26)

    def _prove(negated_prop, name: str, formula: str) -> Dict[str, Any]:
        s = z3.Solver()
        s.add(domain, negated_prop)
        if s.check() == z3.unsat:
            return {"name": name, "formula": formula, "proved": True, "counterexample": None}
        m = s.model()
        return {
            "name": name,
            "formula": formula,
            "proved": False,
            "counterexample": str({d.name(): m[d].as_long() for d in m.decls()}),
        }

    properties = [
        _prove(
            z3.And(stage == 0, act26 == 3),
            "1·2단계 미경유 당일종결 불가 (No Direct Termination)",
            "∀ s, stage = 0 → action(s) ≠ TerminateDay",
        ),
        _prove(
            z3.Or(next_stage < stage, next_stage > stage + 1),
            "단계 순차 단조 전이 (Sequential Stage Monotonicity)",
            "∀ s, stage ≤ next_stage(s) ≤ stage + 1",
        ),
        _prove(
            z3.And(m_close <= 40, stage < 2, act26 != 0),
            "장종료 40분전 이후 1·2단계 차단 (Late-Session Guard)",
            "∀ s, mins_before_close ≤ 40 ∧ stage < 2 → action(s) = Normal",
        ),
        _prove(
            z3.And(stage == 2, drop_bps >= 2000, extra_bps >= 100, dur >= 60, m_close <= 40, act26 != 3),
            "장종료 40분전 이후 3단계 예외 발동 (Stage-3 Close Override)",
            "∀ s, stage = 2 ∧ drop ≥ 20% ∧ extra ≥ 1% ∧ dur ≥ 60s ∧ mins_before_close ≤ 40 → TerminateDay",
        ),
        _prove(
            z3.And(stage == 1, extra_bps < 100, act26 == 2),
            "1% 추가 하락 미충족 시 2단계 발동 차단 (Extra-Drop Guard)",
            "∀ s, stage = 1 ∧ extra_drop < 1% → action(s) ≠ Stage2Halt",
        ),
    ]

    # 2014 vs 2026 의미적 신구대조 반례 3종 자동 합성
    diff_witnesses: List[Dict[str, Any]] = []
    scenarios = [
        ("1단계 임계 하향 (8%~10% 구간: 구 미발동 → 신 1단계 중단)", z3.And(stage == 0, act14 == 0, act26 == 1)),
        ("2단계 신설 (1단계 이후 15%+ 하락: 구 미발동 → 신 2단계 중단)", z3.And(stage == 1, act14 == 0, act26 == 2)),
        ("3단계 당일종결 신설 (장종료 40분전 이후 20%+ 하락: 구 미발동 → 신 당일종결)", z3.And(stage == 2, m_close <= 40, act14 == 0, act26 == 3)),
    ]
    for title, cond in scenarios:
        s = z3.Solver()
        s.add(domain, cond)
        if s.check() == z3.sat:
            m = s.model()
            st_v = int(m[stage].as_long())
            dr_v = int(m[drop_bps].as_long())
            ex_v = int(m[extra_bps].as_long())
            du_v = int(m[dur].as_long())
            mc_v = int(m[m_close].as_long())
            a14_v = int(m.eval(act14).as_long())
            a26_v = int(m.eval(act26).as_long())
            diff_witnesses.append({
                "차이 시나리오": title,
                "단계(stage)": st_v,
                "전일대비 하락률(%)": dr_v / 100.0,
                "직전단계대비 추가하락(%)": ex_v / 100.0,
                "지속시간(초)": du_v,
                "장종료 잔여(분)": mc_v,
                "2014 구규정 판정": CB_ACTION_LABELS[a14_v],
                "2026 현행 판정": CB_ACTION_LABELS[a26_v],
            })

    return {
        "all_proved": all(pr["proved"] for pr in properties),
        "properties": properties,
        "semantic_diff_witnesses": diff_witnesses,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
    }


# ----------------------------------------------------------------------
# 4. 도메인 C: 자진 상장폐지 요건 & 재량 분리 (유가증권시장 상장규정 제7조)
# ----------------------------------------------------------------------
SECURITY_TYPES = {
    0: "일반 주권 (보통주·우선주)",
    1: "기업인수목적회사주권 (SPAC · 제1항제1호 금지)",
    2: "상장지수펀드·외국ETF (제1항제2호 금지)",
    3: "환매금지 투자회사주권·수익증권 (제1항제3호 금지)",
    4: "주식워런트증권 (ELW · 제2항제1호 조건부 허용)",
    5: "상장지수증권 (ETN · 제2항제2호 조건부 허용)",
    6: "채무증권·외국채무증권 (제4항제3호 심의면제)",
}

REVIEW_OUTCOME_LABELS = {
    0: "신청 불가 (NotApplicable)",
    1: "상장공시위원회 심의 면제 확정 (기계 판정 · 제4항제1~3호)",
    2: "상장공시위원회 심의 필요 — 단, 제4항제4호 거래소 인정 시 면제 가능 (재량 영역)",
    3: "거래소 재량 인정으로 상장공시위원회 심의 생략 (제4항제4호 재량 행사)",
}


def _z3_delisting_can_apply(sec_type, holding_bps, listing_days):
    """제7조제1항·제2항 신청 가능 여부 Z3 논리식."""
    # 제1항 단서 금지: SPAC(1), ETF(2), 환매금지(3)
    prohibited_p1 = z3.Or(sec_type == 1, sec_type == 2, sec_type == 3)
    # 제2항 '제1항에도 불구하고' 특례: ELW(4) 전부보유(10000), ETN(5) 전부보유 OR (1년 경과[>365] ∧ ≥95%[9500])
    elw_ok = z3.And(sec_type == 4, holding_bps == 10000)
    etn_ok = z3.And(sec_type == 5, z3.Or(holding_bps == 10000, z3.And(listing_days > 365, holding_bps >= 9500)))
    general_ok = z3.Or(sec_type == 0, sec_type == 6)
    return z3.And(z3.Not(prohibited_p1), z3.Or(general_ok, elw_ok, etn_ok))


def _z3_delisting_review(sec_type, can_apply, moving_to_kosdaq, exchange_discretion):
    """
    제7조제4항 상장공시위원회 심의 판정 (기계 판정과 재량 영역의 타입 레벨 분리):
      0 = NotApplicable (신청 불가)
      1 = StatutoryExempt (제1~3호 기계 판정 면제)
      2 = CommitteeRequiredOrDiscretionary (심의 필요 — 제4호 거래소 재량 미행사)
      3 = DiscretionaryExempt (제4호 거래소 재량 인정으로 면제)
    """
    stat_exempt = z3.Or(
        z3.And(sec_type == 0, moving_to_kosdaq),   # 제4항제1호: 코스닥 이전상장
        z3.Or(sec_type == 4, sec_type == 5),       # 제4항제2호: 제2항 ELW/ETN 신청
        sec_type == 6,                             # 제4항제3호: 채무증권·외국채무증권
    )
    return z3.If(
        z3.Not(can_apply),
        0,
        z3.If(stat_exempt, 1, z3.If(exchange_discretion, 3, 2)),
    )


def evaluate_voluntary_delisting(
    *,
    sec_type: int,
    holding_pct: float = 0.0,
    listing_days: int = 0,
    moving_to_kosdaq: bool = False,
    exchange_discretion_exempt: bool = False,
) -> Dict[str, Any]:
    """유가증권시장 상장규정 제7조 단일 시나리오 결정론적 판정 + 근거 조항 추적."""
    holding_bps = round(holding_pct * 100)
    citations: List[str] = []

    if sec_type in (1, 2, 3):
        can_apply = False
        citations.append(f"유가증권시장 상장규정 제7조제1항제{sec_type}호 (상장폐지 신청 금지 증권)")
        apply_reason = f"{SECURITY_TYPES[sec_type]}은 제7조제1항 단서에 따라 자진 상장폐지를 신청할 수 없습니다."
    elif sec_type == 4:
        can_apply = (holding_bps == 10000)
        citations.append("유가증권시장 상장규정 제7조제2항제1호 (ELW 전부보유 요건)")
        apply_reason = (
            "ELW 발행인·LP가 해당 증권을 전부(100%) 보유하여 신청 가능합니다."
            if can_apply
            else f"ELW는 100% 전부 보유 시에만 신청 가능합니다 (현재 {holding_pct:.2f}%)."
        )
    elif sec_type == 5:
        full_hold = (holding_bps == 10000)
        after_1y_95 = (listing_days > 365 and holding_bps >= 9500)
        can_apply = full_hold or after_1y_95
        citations.append("유가증권시장 상장규정 제7조제2항제2호가목·나목 (ETN 조건부 허용)")
        if full_hold:
            apply_reason = "ETN 전부 보유(제2호가목) 요건을 충족하여 신청 가능합니다."
        elif after_1y_95:
            apply_reason = f"ETN 상장기간 1년 경과({listing_days}일 > 365일) 및 95% 이상 보유({holding_pct:.2f}% ≥ 95%) 요건(제2호나목) 충족."
        else:
            apply_reason = (
                f"ETN 신청 불가: 전부 보유(100%) 또는 상장기간 1년 경과(>365일, 현재 {listing_days}일) ∧ "
                f"95% 이상 보유(현재 {holding_pct:.2f}%) 요건 미충족."
            )
    else:
        can_apply = True
        citations.append("유가증권시장 상장규정 제7조제1항 본문 (원칙적 신청 허용)")
        apply_reason = f"{SECURITY_TYPES.get(sec_type, '증권')}은 제7조제1항 본문에 따라 자진 상장폐지 신청이 가능합니다."

    # 제4항 상장공시위원회 심의 및 재량 분리
    if not can_apply:
        review_code = 0
        is_discretionary_zone = False
    elif sec_type == 0 and moving_to_kosdaq:
        review_code = 1
        is_discretionary_zone = False
        citations.append("유가증권시장 상장규정 제7조제4항제1호 (코스닥 이전상장 심의면제)")
    elif sec_type in (4, 5):
        review_code = 1
        is_discretionary_zone = False
        citations.append("유가증권시장 상장규정 제7조제4항제2호 (제2항 ELW/ETN 심의면제)")
    elif sec_type == 6:
        review_code = 1
        is_discretionary_zone = False
        citations.append("유가증권시장 상장규정 제7조제4항제3호 (채무증권 심의면제)")
    else:
        is_discretionary_zone = True
        if exchange_discretion_exempt:
            review_code = 3
            citations.append("유가증권시장 상장규정 제7조제4항제4호 (거래소 재량 심의생략 인정)")
        else:
            review_code = 2
            citations.append("유가증권시장 상장규정 제7조제4항 본문 (상장공시위원회 심의 필요; 제4호 재량 판단 가능)")

    return {
        "can_apply": can_apply,
        "apply_reason": apply_reason,
        "review_code": review_code,
        "review_label": REVIEW_OUTCOME_LABELS[review_code],
        "is_discretionary_zone": is_discretionary_zone,
        "citations": citations,
    }


def verify_voluntary_delisting_z3() -> Dict[str, Any]:
    """Z3 SMT로 유가증권시장 상장규정 제7조의 5대 논리 불변식 및 경계 사례 증명."""
    _require_z3()
    t0 = time.monotonic()

    sec = z3.Int("sec_type")
    hold = z3.Int("holding_bps")
    days = z3.Int("listing_days")
    kosdaq = z3.Bool("moving_to_kosdaq")
    disc = z3.Bool("exchange_discretion")

    domain = z3.And(sec >= 0, sec <= 6, hold >= 0, hold <= 10000, days >= 0)
    can_apply = _z3_delisting_can_apply(sec, hold, days)
    review = _z3_delisting_review(sec, can_apply, kosdaq, disc)

    def _prove(negated_prop, name: str, formula: str) -> Dict[str, Any]:
        s = z3.Solver()
        s.add(domain, negated_prop)
        if s.check() == z3.unsat:
            return {"name": name, "formula": formula, "proved": True, "counterexample": None}
        m = s.model()
        return {
            "name": name,
            "formula": formula,
            "proved": False,
            "counterexample": str({d.name(): str(m[d]) for d in m.decls()}),
        }

    properties = [
        _prove(
            z3.And(z3.Or(sec == 1, sec == 2, sec == 3), can_apply),
            "SPAC·ETF·환매금지펀드 절대 신청불가 (Absolute Prohibition)",
            "∀ s, sec ∈ {SPAC, ETF, ClosedFund} → ¬CanApply(s)",
        ),
        _prove(
            z3.And(sec == 4, hold < 10000, can_apply),
            "ELW 전부보유(100%) 엄격 요건 (ELW Full-Holding Requirement)",
            "∀ s, sec = ELW ∧ holding < 100% → ¬CanApply(s)",
        ),
        _prove(
            z3.And(sec == 5, days == 365, hold == 9500, can_apply),
            "ETN '1년 경과' 엄격 경계 검증 (Exact 365d Rejected)",
            "∀ s, sec = ETN ∧ listing_days = 365 ∧ holding = 95% → ¬CanApply(s)",
        ),
        _prove(
            z3.And(sec == 5, days > 365, hold >= 9500, z3.Not(z3.And(can_apply, review == 1))),
            "ETN 1년 경과·95% 이상 시 신청허용 및 심의면제 자동 성립",
            "∀ s, sec = ETN ∧ days > 365 ∧ holding ≥ 95% → CanApply(s) ∧ StatutoryExempt(s)",
        ),
        _prove(
            z3.And(review == 3, z3.Or(z3.Not(can_apply), sec == 4, sec == 5, sec == 6)),
            "거래소 재량 영역 격리 (Discretion Isolation Invariant)",
            "∀ s, DiscretionaryExempt(s) → CanApply(s) ∧ sec ∉ {ELW, ETN, Bond}",
        ),
    ]

    # 경계 사례(Boundary Witnesses) 자동 추출
    boundary_cases = []
    for label, cond in [
        ("ETN 상장기간 경계(미경과): 정확히 365일 · 95% 보유", z3.And(sec == 5, days == 365, hold == 9500)),
        ("ETN 상장기간 경계(경과): 366일 · 95% 보유", z3.And(sec == 5, days == 366, hold == 9500)),
        ("ELW 99.99% 보유 (1bp 미달)", z3.And(sec == 4, hold == 9999, days == 500)),
        ("일반주권 코스닥 이전상장 (제4항제1호 기계면제)", z3.And(sec == 0, kosdaq == True, disc == False)),
        ("일반주권 단순 자진상폐 (제4항제4호 재량 판단 영역)", z3.And(sec == 0, kosdaq == False, disc == False)),
    ]:
        s = z3.Solver()
        s.add(domain, cond)
        if s.check() == z3.sat:
            m = s.model()
            ca_v = z3.is_true(m.eval(can_apply))
            rv_v = int(m.eval(review).as_long())
            boundary_cases.append({
                "경계 시나리오": label,
                "신청 가능": "✅ 가능" if ca_v else "❌ 불가",
                "심의/재량 판정": REVIEW_OUTCOME_LABELS[rv_v],
            })

    return {
        "all_proved": all(pr["proved"] for pr in properties),
        "properties": properties,
        "boundary_cases": boundary_cases,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
    }


# ----------------------------------------------------------------------
# 5. Lean 4 커널 증명 실행기 및 증명서(Certificate) 로더
# ----------------------------------------------------------------------
def get_lean4_version() -> Optional[str]:
    lean_bin = shutil.which("lean")
    if not lean_bin:
        return None
    try:
        out = subprocess.run([lean_bin, "--version"], capture_output=True, text=True, timeout=10, check=False)
        return out.stdout.strip().splitlines()[0] if out.returncode == 0 and out.stdout.strip() else None
    except Exception:
        return None


def _try_load_matching_manifest(lean_files: Sequence[Path], lean_bin: Optional[str]) -> Optional[Dict[str, Any]]:
    """formal/proof_manifest.json의 각 모듈 SHA-256이 현재 .lean 파일과 완전 일치하면 캐시 반환."""
    if not lean_files or not PROOF_MANIFEST_PATH.exists():
        return None
    try:
        cached = json.loads(PROOF_MANIFEST_PATH.read_text(encoding="utf-8"))
        if not cached.get("all_verified"):
            return None
        cached_mods = {m.get("path"): m for m in cached.get("modules") or [] if m.get("verified")}
        if len(cached_mods) != len(lean_files):
            return None
        for lf in lean_files:
            rel = str(lf.relative_to(PROJECT_ROOT))
            mod = cached_mods.get(rel)
            if not mod:
                return None
            sha = hashlib.sha256(lf.read_bytes()).hexdigest()
            if mod.get("sha256") != sha:
                return None
        cached["live_kernel_available"] = bool(lean_bin)
        return cached
    except Exception:
        return None


def verify_lean4_files(
    lean_files: Optional[Sequence[Path]] = None,
    save_manifest: bool = False,
    use_manifest_cache: bool = False,
) -> Dict[str, Any]:
    """
    formal/KRXRules/*.lean 파일들을 실제 Lean 4 커널(`lean`)로 컴파일 검증하고
    `sorry` 0건 여부·정리 목록·SHA-256 해시를 포함한 증명서(Certificate) 반환.
    - use_manifest_cache=True(기본 False): 모든 .lean 파일의 SHA-256이 `formal/proof_manifest.json`과
      일치하면 `lean` 재실행을 생략하고 증명서를 즉시 반환.
    - 로컬에 `lean`이 없는 클라우드 환경에서는 사전 생성된 `formal/proof_manifest.json`을 로드.
    """
    is_default_set = lean_files is None
    if lean_files is None:
        rules_dir = FORMAL_DIR / "KRXRules"
        lean_files = sorted(rules_dir.glob("*.lean")) if rules_dir.is_dir() else []
    else:
        lean_files = list(lean_files)

    lean_bin = shutil.which("lean")

    if use_manifest_cache and not save_manifest and is_default_set:
        cached = _try_load_matching_manifest(lean_files, lean_bin)
        if cached is not None:
            return cached

    if not lean_bin:
        if PROOF_MANIFEST_PATH.exists():
            cached = json.loads(PROOF_MANIFEST_PATH.read_text(encoding="utf-8"))
            cached["live_kernel_available"] = False
            return cached
        return {
            "live_kernel_available": False,
            "lean_version": None,
            "all_verified": False,
            "modules": [],
        }

    def _verify_one(lf: Path) -> Dict[str, Any]:
        src = lf.read_text(encoding="utf-8")
        sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
        # 주석 제거 후 실제 코드 내 `sorry` / `axiom` 사용 여부 엄격 감사
        code_no_block = re.sub(r"/-.*?-/", "", src, flags=re.S)
        code_no_line = re.sub(r"--[^\n]*", "", code_no_block)
        sorry_cnt = len(re.findall(r"\bsorry\b", code_no_line))
        axiom_cnt = len(re.findall(r"\baxiom\b", code_no_line))
        theorems = re.findall(r"\btheorem\s+([A-Za-z0-9_']+)", code_no_line)

        t0 = time.monotonic()
        proc = subprocess.run(
            [lean_bin, str(lf)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        verified = (proc.returncode == 0) and (sorry_cnt == 0) and (axiom_cnt == 0)

        return {
            "module": lf.stem,
            "path": str(lf.relative_to(PROJECT_ROOT)),
            "sha256": sha,
            "theorem_count": len(theorems),
            "theorems": theorems,
            "sorry_count": sorry_cnt,
            "axiom_count": axiom_cnt,
            "returncode": proc.returncode,
            "verified": verified,
            "elapsed_ms": elapsed_ms,
            "stderr": (proc.stderr or "").strip()[:400],
        }

    if len(lean_files) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(lean_files) + 1)) as pool:
            ver_fut = pool.submit(get_lean4_version)
            mod_futs = [pool.submit(_verify_one, lf) for lf in lean_files]
            lean_ver = ver_fut.result()
            modules_res = [f.result() for f in mod_futs]
    else:
        lean_ver = get_lean4_version()
        modules_res = [_verify_one(lf) for lf in lean_files]

    result = {
        "live_kernel_available": True,
        "lean_version": lean_ver,
        "verified_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "all_verified": bool(modules_res) and all(m["verified"] for m in modules_res),
        "total_theorems": sum(m["theorem_count"] for m in modules_res),
        "total_sorries": sum(m["sorry_count"] for m in modules_res),
        "modules": modules_res,
    }

    if save_manifest:
        FORMAL_DIR.mkdir(parents=True, exist_ok=True)
        PROOF_MANIFEST_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    return result


def run_phase3_formal_suite(
    conn: Optional[Any] = None,
    use_manifest_cache: bool = False,
) -> Dict[str, Any]:
    """3대 핵심 KRX 규칙의 Z3/SMT 검증 + DB 원문 출처 해시 + Lean 4 커널 증명 통합 실행."""
    # 1) DB에서 실시간 호가가격단위 구간표 추출 (실패 시 표준 폴백)
    provenance: Dict[str, Any] = {}
    kospi_2026 = KOSPI_2026_EQUITY_TICKS
    kosdaq_2026 = KOSPI_2026_EQUITY_TICKS
    kosdaq_2022 = KOSDAQ_2022_EQUITY_TICKS
    etf_2023: List[TickBracket] = [TickBracket(1, None, 5, "제32조제②항 단서")]
    etf_2026: List[TickBracket] = [
        TickBracket(1, 2000, 1, "제32조제②항제2호가목"),
        TickBracket(2000, None, 5, "제32조제②항제2호나목"),
    ]

    if conn is not None:
        # 'latest' 개정일을 규정별 1회 일괄 조회하여 중복 DB 왕복 제거
        latest_regs = (
            "유가증권시장 업무규정",
            "유가증권시장 업무규정 시행세칙",
            "코스닥시장 업무규정 시행세칙",
            "유가증권시장 상장규정",
        )
        is_pg = "sqlite3" not in (type(conn).__module__ or "")
        ph = "%s" if is_pg else "?"
        placeholders = ", ".join([ph] * len(latest_regs))
        cur = conn.cursor()
        cur.execute(
            f"SELECT regulation_name, MAX(reg_date) FROM regulation_history "
            f"WHERE regulation_name IN ({placeholders}) GROUP BY regulation_name",
            latest_regs,
        )
        latest_map = {str(r[0]): str(r[1]) for r in cur.fetchall() if r[0] and r[1]}

        kospi_sechik_latest = latest_map.get("유가증권시장 업무규정 시행세칙", "latest")
        kosdaq_sechik_latest = latest_map.get("코스닥시장 업무규정 시행세칙", "latest")
        kospi_rule_latest = latest_map.get("유가증권시장 업무규정", "latest")
        kospi_list_latest = latest_map.get("유가증권시장 상장규정", "latest")

        b_k26, p_k26 = load_tick_brackets_from_db(conn, "유가증권시장 업무규정 시행세칙", kospi_sechik_latest, "equity")
        if b_k26:
            kospi_2026 = b_k26
        provenance["kospi_tick_2026"] = p_k26

        b_q26, p_q26 = load_tick_brackets_from_db(conn, "코스닥시장 업무규정 시행세칙", kosdaq_sechik_latest, "equity")
        if b_q26:
            kosdaq_2026 = b_q26
        provenance["kosdaq_tick_2026"] = p_q26

        b_q22, p_q22 = load_tick_brackets_from_db(conn, "코스닥시장 업무규정 시행세칙", "20220714", "equity")
        if b_q22:
            kosdaq_2022 = b_q22
        provenance["kosdaq_tick_2022"] = p_q22

        b_e23, _ = load_tick_brackets_from_db(conn, "유가증권시장 업무규정 시행세칙", "20230125", "etf_etn")
        if b_e23:
            etf_2023 = b_e23
        b_e26, _ = load_tick_brackets_from_db(conn, "유가증권시장 업무규정 시행세칙", kospi_sechik_latest, "etf_etn")
        if b_e26:
            etf_2026 = b_e26

        provenance["circuit_breaker_2026"] = compute_clauses_provenance(
            conn, "유가증권시장 업무규정", kospi_rule_latest, ["제25조"]
        )
        provenance["circuit_breaker_sechik_2026"] = compute_clauses_provenance(
            conn, "유가증권시장 업무규정 시행세칙", kospi_sechik_latest, ["제39조"]
        )
        provenance["voluntary_delisting_2026"] = compute_clauses_provenance(
            conn, "유가증권시장 상장규정", kospi_list_latest, ["제7조"]
        )

    tick_kospi_ver = verify_tick_brackets_z3(kospi_2026)
    tick_kosdaq_ver = verify_tick_brackets_z3(kosdaq_2026)
    tick_market_equiv = semantic_diff_tick_z3(kospi_2026, kosdaq_2026, "유가증권(2026)", "코스닥(2026)")
    tick_kosdaq_hist_diff = semantic_diff_tick_z3(kosdaq_2022, kosdaq_2026, "코스닥(2022 구규정)", "코스닥(2026 현행)")
    tick_etf_hist_diff = semantic_diff_tick_z3(etf_2023, etf_2026, "유가증권 ETF/ETN(2023.01)", "유가증권 ETF/ETN(2026 현행)")
    price_limit_diff = semantic_diff_price_limit_z3(base_price=10000)

    cb_ver = verify_circuit_breaker_z3()
    delist_ver = verify_voluntary_delisting_z3()
    lean_ver = verify_lean4_files(save_manifest=False, use_manifest_cache=use_manifest_cache)

    return {
        "provenance": provenance,
        "tick_size": {
            "kospi_2026_brackets": kospi_2026,
            "kosdaq_2026_brackets": kosdaq_2026,
            "kosdaq_2022_brackets": kosdaq_2022,
            "etf_2023_brackets": etf_2023,
            "etf_2026_brackets": etf_2026,
            "kospi_2026_verify": tick_kospi_ver,
            "kosdaq_2026_verify": tick_kosdaq_ver,
            "market_equivalence": tick_market_equiv,
            "kosdaq_2022_vs_2026_diff": tick_kosdaq_hist_diff,
            "etf_2023_vs_2026_diff": tick_etf_hist_diff,
            "price_limit_diff": price_limit_diff,
        },
        "circuit_breaker": cb_ver,
        "voluntary_delisting": delist_ver,
        "lean4": lean_ver,
    }
