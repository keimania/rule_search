/-!
  KRX Formal Verification Module 2: Stock Market Circuit Breaker 3-Stage FSM
  ==========================================================================
  Statutory Basis:
  - 유가증권시장 업무규정 제25조 (주식시장 등의 매매거래중단 등, 2014 구규정 vs 2015/2026 현행)
  - 유가증권시장 업무규정 시행세칙 제39조 (1% 추가하락 요건, 장개시후 1분, 장종료 40분전 예외 및 3단계 단서)

  Zero-sorry, zero-axiom kernel-checked proofs (Lean 4).
-/

namespace KRXRules.CircuitBreaker

inductive CBStage where
  | stage0  -- 당일 미발동
  | stage1  -- 1단계 발동·재개 완료
  | stage2  -- 2단계 발동·재개 완료
  | stage3  -- 3단계 당일 종결 완료
  deriving DecidableEq, Repr

def CBStage.toNat : CBStage → Nat
  | .stage0 => 0
  | .stage1 => 1
  | .stage2 => 2
  | .stage3 => 3

inductive CBAction where
  | normal
  | halt20MinStage1
  | halt20MinStage2
  | terminateDay
  deriving DecidableEq, Repr

structure MarketState where
  stage : CBStage
  dropBps : Nat         -- 직전 매매거래일 최종 수치 대비 하락률 (1% = 100 bps)
  extraDropBps : Nat    -- 직전 중단 시점 대비 추가 하락률 (1% = 100 bps)
  durationSec : Nat     -- 지속 시간 (초)
  minsAfterOpen : Nat   -- 장 개시 후 경과 시간 (분)
  minsBeforeClose : Nat -- 장 종료까지 잔여 시간 (분)
  deriving DecidableEq, Repr

/-- 현행(2026) 서킷브레이커 3단계 상태기계 전이 규칙 (규정 제25조 + 세칙 제39조) -/
def evalCB2026 (s : MarketState) : CBAction :=
  match s.stage with
  | .stage0 =>
      if s.dropBps ≥ 800 ∧ s.durationSec ≥ 60 ∧ s.minsAfterOpen ≥ 1 ∧ s.minsBeforeClose > 40 then
        .halt20MinStage1
      else .normal
  | .stage1 =>
      if s.dropBps ≥ 1500 ∧ s.extraDropBps ≥ 100 ∧ s.durationSec ≥ 60 ∧ s.minsBeforeClose > 40 then
        .halt20MinStage2
      else .normal
  | .stage2 =>
      -- 세칙 제39조제2항 단서: 3단계 매매거래중단 및 종결은 장종료 40분전 이후에도 적용
      if s.dropBps ≥ 2000 ∧ s.extraDropBps ≥ 100 ∧ s.durationSec ≥ 60 then
        .terminateDay
      else .normal
  | .stage3 => .normal

/-- 2014년 구규정 서킷브레이커 (규정 제25조: 직전일 대비 10% 이상 하락 1분 지속 시 1회 20분 중단) -/
def evalCB2014 (s : MarketState) : CBAction :=
  match s.stage with
  | .stage0 =>
      if s.dropBps ≥ 1000 ∧ s.durationSec ≥ 60 ∧ s.minsAfterOpen ≥ 1 ∧ s.minsBeforeClose > 40 then
        .halt20MinStage1
      else .normal
  | _ => .normal

def nextStage2026 (s : MarketState) : CBStage :=
  match evalCB2026 s with
  | .normal => s.stage
  | .halt20MinStage1 => .stage1
  | .halt20MinStage2 => .stage2
  | .terminateDay => .stage3

/-! ### Formal Safety Invariants (Machine-Checked by Lean 4 Kernel) -/

/-- 정리 1: 1·2단계를 거치지 않고 미발동(stage0) 상태에서 즉시 당일종결(3단계)로 직행할 수 없다. -/
theorem no_direct_jump_to_termination (s : MarketState) (h : s.stage = CBStage.stage0) :
    evalCB2026 s ≠ CBAction.terminateDay := by
  simp only [evalCB2026, h]
  split <;> decide

/-- 정리 2: 서킷브레이커 단계는 단조 증가하며 한 번의 전이에서 최대 1단계만 상승한다. -/
theorem stage_monotone_and_stepwise (s : MarketState) :
    s.stage.toNat ≤ (nextStage2026 s).toNat ∧ (nextStage2026 s).toNat ≤ s.stage.toNat + 1 := by
  cases h : s.stage
  · simp only [nextStage2026, evalCB2026, h]
    cases (inferInstance : Decidable (s.dropBps ≥ 800 ∧ s.durationSec ≥ 60 ∧ s.minsAfterOpen ≥ 1 ∧ s.minsBeforeClose > 40)) with
    | isTrue hc => simp [hc, CBStage.toNat]
    | isFalse hc => simp [hc, CBStage.toNat]
  · simp only [nextStage2026, evalCB2026, h]
    cases (inferInstance : Decidable (s.dropBps ≥ 1500 ∧ s.extraDropBps ≥ 100 ∧ s.durationSec ≥ 60 ∧ s.minsBeforeClose > 40)) with
    | isTrue hc => simp [hc, CBStage.toNat]
    | isFalse hc => simp [hc, CBStage.toNat]
  · simp only [nextStage2026, evalCB2026, h]
    cases (inferInstance : Decidable (s.dropBps ≥ 2000 ∧ s.extraDropBps ≥ 100 ∧ s.durationSec ≥ 60)) with
    | isTrue hc => simp [hc, CBStage.toNat]
    | isFalse hc => simp [hc, CBStage.toNat]
  · simp [nextStage2026, evalCB2026, h, CBStage.toNat]

/-- 정리 3: 장종료 40분전 이후(minsBeforeClose ≤ 40)에는 1·2단계가 절대 발동되지 않는다 (세칙 제39조제2항 본문). -/
theorem late_session_blocks_stage1_and_stage2
    (s : MarketState)
    (hLate : s.minsBeforeClose ≤ 40)
    (hSt : s.stage = CBStage.stage0 ∨ s.stage = CBStage.stage1) :
    evalCB2026 s = CBAction.normal := by
  rcases hSt with h0 | h1
  · simp only [evalCB2026, h0]
    split
    · omega
    · rfl
  · simp only [evalCB2026, h1]
    split
    · omega
    · rfl

/-- 정리 4: 세칙 제39조제2항 단서에 따라 3단계 요건 충족 시 장종료 40분전 이후에도 당일 종결이 발동된다. -/
theorem late_session_allows_stage3
    (s : MarketState)
    (hSt : s.stage = CBStage.stage2)
    (hDrop : s.dropBps ≥ 2000)
    (hExtra : s.extraDropBps ≥ 100)
    (hDur : s.durationSec ≥ 60) :
    evalCB2026 s = CBAction.terminateDay := by
  simp only [evalCB2026, hSt]
  simp [hDrop, hExtra, hDur]

/-- 정리 5: 1단계 중단 시점 대비 1%(100bps) 추가 하락 요건 미충족 시 2단계는 발동되지 않는다 (세칙 제39조제1항제1호). -/
theorem extra_drop_guard_stage2
    (s : MarketState)
    (hSt : s.stage = CBStage.stage1)
    (hExtra : s.extraDropBps < 100) :
    evalCB2026 s = CBAction.normal := by
  simp only [evalCB2026, hSt]
  split
  · omega
  · rfl

/-- 정리 6 (의미적 신구대조 반례 1): 8.5% 하락(1분 지속) 시 2014 구규정은 미발동이나 현행은 1단계 중단이 발동된다. -/
theorem cb_2014_vs_2026_divergence_at_850bps :
    let s : MarketState := {
      stage := .stage0, dropBps := 850, extraDropBps := 0,
      durationSec := 60, minsAfterOpen := 30, minsBeforeClose := 120
    }
    evalCB2014 s = CBAction.normal ∧ evalCB2026 s = CBAction.halt20MinStage1 := by
  decide

/-- 정리 7 (의미적 신구대조 반례 2): 장종료 20분 전 2단계 후 21% 하락 시 2014 구규정은 미발동이나 현행은 당일종결. -/
theorem cb_2014_vs_2026_divergence_stage3_late :
    let s : MarketState := {
      stage := .stage2, dropBps := 2100, extraDropBps := 200,
      durationSec := 60, minsAfterOpen := 300, minsBeforeClose := 20
    }
    evalCB2014 s = CBAction.normal ∧ evalCB2026 s = CBAction.terminateDay := by
  decide

end KRXRules.CircuitBreaker
