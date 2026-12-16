/-!
  KRX Formal Verification Module 3: Voluntary Delisting & Discretion Separation
  =============================================================================
  Statutory Basis:
  - 유가증권시장 상장규정 제7조 (신청에 따른 상장폐지, 2026.9.23 현행)
    · 제1항: 원칙 허용 + 단서 금지(SPAC, ETF/외국ETF, 환매금지 투자회사·수익증권)
    · 제2항: "제1항에도 불구하고" ELW(전부보유 100%) / ETN(전부보유 OR 1년 경과[>365일] ∧ 95% 이상)
    · 제4항: 상장공시위원회 심의 원칙 + 제1~3호 기계적 면제 + 제4호 거래소 재량 인정 분리

  Demonstrates the Computational Law pattern (LegalLean / Catala):
  explicitly separating machine-decidable statutory conditions from
  human/exchange discretion (`exchangeDiscretionExempt`).

  Zero-sorry, zero-axiom kernel-checked proofs (Lean 4).
-/

namespace KRXRules.VoluntaryDelisting

inductive SecurityType where
  | commonEquity   -- 일반 주권 (보통주·우선주)
  | spac           -- 기업인수목적회사주권 (제1항제1호 금지)
  | etf            -- 상장지수펀드·외국ETF (제1항제2호 금지)
  | closedFund     -- 환매청구 금지 투자회사주권·수익증권 (제1항제3호 금지)
  | elw            -- 주식워런트증권 (제2항제1호 특례)
  | etn            -- 상장지수증권 (제2항제2호 특례)
  | debt           -- 채무증권·외국채무증권 (제4항제3호 면제)
  deriving DecidableEq, Repr

structure DelistingRequest where
  secType : SecurityType
  holdingBps : Nat                 -- 발행인·LP 보유비율 (100% = 10000 bps)
  listingDays : Nat                -- 상장기간 (일; "1년 경과" = listingDays > 365)
  movingToKosdaq : Bool            -- 제4항제1호: 코스닥시장 이전상장 목적 여부
  exchangeDiscretionExempt : Bool  -- 제4항제4호: 거래소의 투자자보호 측면 심의불요 인정(재량 술어)
  deriving DecidableEq, Repr

inductive ReviewOutcome where
  | notApplicable          -- 신청 불가 (제1항·제2항 미충족)
  | statutoryExempt        -- 기계 판정 심의 면제 (제4항제1~3호)
  | committeeRequired      -- 상장공시위원회 심의 필요 (제4항 본문; 제4호 재량 미행사)
  | discretionaryExempt    -- 거래소 재량 심의 생략 (제4항제4호)
  deriving DecidableEq, Repr

/-- 제7조제1항·제2항 자진 상장폐지 신청 가능 여부 -/
def canApply (r : DelistingRequest) : Bool :=
  match r.secType with
  | .spac | .etf | .closedFund => false
  | .elw => decide (r.holdingBps = 10000)
  | .etn => decide (r.holdingBps = 10000 ∨ (r.listingDays > 365 ∧ r.holdingBps ≥ 9500))
  | .commonEquity | .debt => true

def isForbidden (r : DelistingRequest) : Bool := !(canApply r)

/-- 제7조제4항 상장공시위원회 심의 및 거래소 재량 분리 판정 -/
def evalReview (r : DelistingRequest) : ReviewOutcome :=
  if !canApply r then
    .notApplicable
  else
    match r.secType with
    | .elw | .etn => .statutoryExempt                              -- 제4항제2호
    | .debt => .statutoryExempt                                    -- 제4항제3호
    | .commonEquity =>
        if r.movingToKosdaq then .statutoryExempt                  -- 제4항제1호
        else if r.exchangeDiscretionExempt then .discretionaryExempt  -- 제4항제4호 (재량)
        else .committeeRequired
    | .spac | .etf | .closedFund => .notApplicable

/-! ### Formal Invariants (Machine-Checked by Lean 4 Kernel) -/

/-- 정리 1 (무모순성): 어떠한 증권 요청에서도 신청 허용과 신청 금지가 동시에 성립할 수 없다. -/
theorem apply_decision_non_contradiction (r : DelistingRequest) :
    ¬(canApply r = true ∧ isForbidden r = true) := by
  unfold isForbidden
  cases canApply r <;> decide

/-- 정리 2: SPAC·ETF·환매금지 펀드는 보유비율·상장기간과 무관하게 절대 신청할 수 없다 (제1항 단서). -/
theorem spac_always_forbidden (r : DelistingRequest) (h : r.secType = SecurityType.spac) :
    canApply r = false := by
  unfold canApply; rw [h]

theorem etf_always_forbidden (r : DelistingRequest) (h : r.secType = SecurityType.etf) :
    canApply r = false := by
  unfold canApply; rw [h]

theorem closed_fund_always_forbidden (r : DelistingRequest) (h : r.secType = SecurityType.closedFund) :
    canApply r = false := by
  unfold canApply; rw [h]

/-- 정리 3: ELW는 발행인·LP 보유비율이 100%(10000 bps) 미만이면 단 1bp라도 신청 불가 (제2항제1호). -/
theorem elw_strictly_requires_full_holding
    (r : DelistingRequest) (hType : r.secType = SecurityType.elw) (hHold : r.holdingBps < 10000) :
    canApply r = false := by
  unfold canApply
  rw [hType]
  simp
  omega

/-- 정리 4 ('1년 경과' 엄격 경계): 상장기간이 정확히 365일이고 95% 보유한 ETN은 신청 불가 (제2항제2호나목). -/
theorem etn_exact_365_days_95pct_forbidden
    (r : DelistingRequest)
    (hType : r.secType = SecurityType.etn)
    (hDays : r.listingDays = 365)
    (hHold : r.holdingBps = 9500) :
    canApply r = false := by
  unfold canApply
  rw [hType, hDays, hHold]
  decide

/-- 정리 5: 상장기간 1년 경과(>365일) ∧ 95% 이상 보유 ETN은 신청 가능하며 상장공시위원회 심의가 자동 면제된다. -/
theorem etn_after_1year_95pct_allowed_and_exempt
    (r : DelistingRequest)
    (hType : r.secType = SecurityType.etn)
    (hDays : r.listingDays > 365)
    (hHold : r.holdingBps ≥ 9500) :
    canApply r = true ∧ evalReview r = ReviewOutcome.statutoryExempt := by
  have hCan : canApply r = true := by
    unfold canApply
    rw [hType]
    simp [hDays, hHold]
  refine ⟨hCan, ?_⟩
  unfold evalReview
  rw [hCan, hType]
  rfl

/-- 정리 6 (재량 영역 격리 불변식): 제4항제4호 거래소 재량 면제는 오직 '코스닥 이전상장이 아닌 일반 주권의 허용된 신청'에서만 발동된다. -/
theorem discretion_isolated_to_non_kosdaq_common_equity
    (r : DelistingRequest)
    (h : evalReview r = ReviewOutcome.discretionaryExempt) :
    canApply r = true ∧ r.secType = SecurityType.commonEquity ∧ r.movingToKosdaq = false ∧ r.exchangeDiscretionExempt = true := by
  unfold evalReview at h
  cases hCan : canApply r
  · rw [hCan] at h; simp at h
  · rw [hCan] at h
    cases hSec : r.secType <;> rw [hSec] at h <;> simp at h
    · cases hK : r.movingToKosdaq <;> rw [hK] at h <;> simp at h
      cases hD : r.exchangeDiscretionExempt <;> rw [hD] at h <;> simp at h
      exact ⟨rfl, rfl, rfl, rfl⟩

end KRXRules.VoluntaryDelisting
