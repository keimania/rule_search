/-!
  KRX Formal Verification Module 1: Tick Size Schedule & Price Limit Band
  =======================================================================
  Statutory Basis:
  - 유가증권시장 업무규정 제20조(호가의 가격제한폭) · 제21조(호가 및 매매수량단위)
  - 유가증권시장 업무규정 시행세칙 제31조(가격제한폭) · 제32조제2항(호가단위)
  - 코스닥시장 업무규정 시행세칙 제18조제2항(호가단위, 2022.7.14 구규정 vs 2026.9.14 현행)

  Zero-sorry, zero-axiom kernel-checked proofs (Lean 4).
-/

namespace KRXRules.TickSizeAndPriceLimit

/-- 유가증권시장 업무규정 시행세칙 제32조제2항제1호 (2026 현행 주권 호가가격단위, 단위: 원) -/
def kospi2026EquityTick (p : Nat) : Nat :=
  if p < 2000 then 1
  else if p < 5000 then 5
  else if p < 20000 then 10
  else if p < 50000 then 50
  else if p < 200000 then 100
  else if p < 500000 then 500
  else 1000

/-- 코스닥시장 업무규정 시행세칙 제18조제2항 (2026 현행 주권 호가가격단위, 단위: 원) -/
def kosdaq2026EquityTick (p : Nat) : Nat :=
  if p < 2000 then 1
  else if p < 5000 then 5
  else if p < 20000 then 10
  else if p < 50000 then 50
  else if p < 200000 then 100
  else if p < 500000 then 500
  else 1000

/-- 코스닥시장 업무규정 시행세칙 제18조제2항 (2022.7.14 개정 전 주권 호가가격단위, 단위: 원) -/
def kosdaq2022EquityTick (p : Nat) : Nat :=
  if p < 1000 then 1
  else if p < 5000 then 5
  else if p < 10000 then 10
  else if p < 50000 then 50
  else 100

/-- 유가증권시장 시행세칙 제32조제2항 단서 (2023.1.25 구규정 ETF/ETN 호가가격단위: 전 구간 5원) -/
def etf2023Tick (_p : Nat) : Nat := 5

/-- 유가증권시장 시행세칙 제32조제2항제2호 (2026 현행 ETF/ETN 호가가격단위: 2천원 미만 1원, 이상 5원) -/
def etf2026Tick (p : Nat) : Nat :=
  if p < 2000 then 1 else 5

/-- 호가가격단위 미만 절사 + 최소 호가가격단위(1원) 하한 적용 가격제한폭 산식 -/
def calcLimitBand (basePrice pct : Nat) : Nat :=
  let tick := kospi2026EquityTick basePrice
  let raw := ((basePrice * pct) / (100 * tick)) * tick
  if raw < 1 then 1 else raw

/-- 2014년 구규정 가격제한폭 (±15%) -/
def limitBand2014 (basePrice : Nat) : Nat := calcLimitBand basePrice 15

/-- 2026년 현행 일반 종목 가격제한폭 (±30%, 규정 제20조제2항) -/
def limitBand2026 (basePrice : Nat) : Nat := calcLimitBand basePrice 30

/-- 2026년 현행 신규상장일 상한 가격제한폭 (+300% -> 400%, 시행세칙 제31조제3항제1호) -/
def limitBandIPOUpper (basePrice : Nat) : Nat := calcLimitBand basePrice 300

/-- 현행 일반 종목 상한가 -/
def upperLimit2026 (basePrice : Nat) : Nat := basePrice + limitBand2026 basePrice

/-! ### Formal Invariants (Machine-Checked by Lean 4 Kernel) -/

/-- 정리 1: 모든 가격에 대해 유가증권시장 현행 호가가격단위는 엄격한 양수(사각지대 없음). -/
theorem kospi2026_tick_pos (p : Nat) : kospi2026EquityTick p > 0 := by
  unfold kospi2026EquityTick
  split <;> try omega
  split <;> try omega
  split <;> try omega
  split <;> try omega
  split <;> try omega
  split <;> omega

/-- 정리 2: 유가증권시장 현행 호가가격단위는 가격에 대해 단조 증가한다. -/
theorem kospi2026_tick_monotone (p1 p2 : Nat) (h : p1 ≤ p2) :
    kospi2026EquityTick p1 ≤ kospi2026EquityTick p2 := by
  unfold kospi2026EquityTick
  repeat (first | split | omega)

/-- 정리 3: 코스닥시장 2022년 구규정 호가가격단위 역시 가격에 대해 단조 증가한다. -/
theorem kosdaq2022_tick_monotone (p1 p2 : Nat) (h : p1 ≤ p2) :
    kosdaq2022EquityTick p1 ≤ kosdaq2022EquityTick p2 := by
  unfold kosdaq2022EquityTick
  repeat (first | split | omega)

/-- 정리 4 (시장 간 동치성 증명): 2026년 현행 유가증권·코스닥 주권 호가가격단위는 전 구간 수학적으로 동일하다. -/
theorem kospi_kosdaq_2026_equiv (p : Nat) :
    kospi2026EquityTick p = kosdaq2026EquityTick p := by
  rfl

/-- 정리 5 (의미적 신구대조 반례 1): 코스닥 1,000원 종목은 2022년 5원에서 2026년 1원으로 호가단위가 축소되었다. -/
theorem kosdaq_2022_vs_2026_shrink_at_1000 :
    kosdaq2022EquityTick 1000 = 5 ∧ kosdaq2026EquityTick 1000 = 1 := by
  decide

/-- 정리 6 (의미적 신구대조 반례 2): 코스닥 200,000원 종목은 2022년 100원에서 2026년 500원으로 호가단위가 확대되었다. -/
theorem kosdaq_2022_vs_2026_expand_at_200000 :
    kosdaq2022EquityTick 200000 = 100 ∧ kosdaq2026EquityTick 200000 = 500 := by
  decide

/-- 정리 7 (ETF/ETN 2023.10.17 개정 반례): 1,500원 ETF/ETN은 2023.1월 5원에서 현행 1원으로 세분화되었다. -/
theorem etf_2023_vs_2026_diff_at_1500 :
    etf2023Tick 1500 = 5 ∧ etf2026Tick 1500 = 1 := by
  decide

/-- 보조정리: 비율이 커질수록 절사 후 가격제한폭도 단조 증가한다. -/
theorem calcLimitBand_mono_pct (basePrice pct1 pct2 : Nat) (h : pct1 ≤ pct2) :
    calcLimitBand basePrice pct1 ≤ calcLimitBand basePrice pct2 := by
  unfold calcLimitBand
  have hmul : basePrice * pct1 ≤ basePrice * pct2 := Nat.mul_le_mul_left basePrice h
  have hdiv : (basePrice * pct1) / (100 * kospi2026EquityTick basePrice) ≤
              (basePrice * pct2) / (100 * kospi2026EquityTick basePrice) :=
    Nat.div_le_div_right hmul
  have hraw : ((basePrice * pct1) / (100 * kospi2026EquityTick basePrice)) * kospi2026EquityTick basePrice ≤
              ((basePrice * pct2) / (100 * kospi2026EquityTick basePrice)) * kospi2026EquityTick basePrice :=
    Nat.mul_le_mul_right _ hdiv
  dsimp only
  split <;> split <;> omega

/-- 정리 8 (개정 포함성 증명): 모든 기준가격에서 현행(±30%) 가격제한폭은 2014년 구규정(±15%) 이상이다. -/
theorem price_limit_2014_le_2026 (basePrice : Nat) :
    limitBand2014 basePrice ≤ limitBand2026 basePrice :=
  calcLimitBand_mono_pct basePrice 15 30 (by omega)

/-- 정리 9 (특례 포함성 증명): 모든 기준가격에서 신규상장일 상한(+300%)은 일반 종목(+30%) 이상이다. -/
theorem price_limit_2026_le_ipo_upper (basePrice : Nat) :
    limitBand2026 basePrice ≤ limitBandIPOUpper basePrice :=
  calcLimitBand_mono_pct basePrice 30 300 (by omega)

/-- 정리 10 (상한가 엄격 상회): 모든 기준가격에서 현행 상한가는 기준가격보다 엄격히 높다. -/
theorem upper_limit_strictly_above_base (basePrice : Nat) :
    basePrice < upperLimit2026 basePrice := by
  unfold upperLimit2026 limitBand2026 calcLimitBand
  dsimp only
  split <;> omega

end KRXRules.TickSizeAndPriceLimit
