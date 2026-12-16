/-!
# The software-factory stage engine controller

`step` is every control decision of the factory engine. `factory/control.py` mirrors it and `tests/test_control.py`
checks both agree on every state of a grid. Stages are declared in `factory.json` (disabled stages emit `.ok`):

  design -> acceptance -> code -> verify -> compact-pr -> publish -> watch -> done

`verify` converges deterministic validation and adversarial stress-testing / multi-aspect code review:
* `verify.fail` (validation guardrails failed) retries `code` while `iter + 1 < tries .code`.
* `verify.critical` (review critical findings) loops back to `code` with feedback while `reviewLoops < maxReviewLoops`.
* `verify.minor` (non-blocking review findings) loops back to `code` once (`reviewLoops = 0` when `0 < maxReviewLoops`);
  any subsequent `verify.minor` is ignored and proceeds to `compact-pr` (`verified := true`).
* `verify.ok` marks `verified := true` and enters `compact-pr`, a rollback-safe diff-compacting pass:
  * `compact-pr.ok` publishes the compacted verified tree.
  * `compact-pr.fail` emits `.rollback` (restoring the verified snapshot) and retries while `iter + 1 < tries .compactPr`,
    otherwise rolls back and still publishes the verified snapshot (`verified := true`).
  * `compact-pr` never loses `verified := true`, never replans, and never fails a verified run.
* Any exhausted stage or `.redesign` triggers `replan` (back to `design`) while `replans < maxReplans`.
* `.timeout` enforces the session wall-clock timebound immediately.
-/
namespace Factory

inductive Stage where
  | design | acceptance | code | verify | compactPr | publish | watch | done
  deriving DecidableEq, Repr

inductive Outcome where
  | ok          -- stage and its guardrails passed (or stage is disabled)
  | fail        -- stage/validation guardrails failed
  | minor       -- verify review found non-blocking issues: one pass back to code, ignored thereafter
  | critical    -- verify review found critical issues: loop back to code with feedback
  | planDefect  -- verify detected a frozen-plan defect: route straight to acceptance
  | redesign    -- fundamental design defect: go straight back to design
  | feedback    -- watch: a reviewer asked for a change on the PR
  | timeout     -- hard session wall-clock timebound reached
  deriving DecidableEq, Repr

inductive Effect where
  | none
  | replan           -- archive attempt, design again (model decides worktree reset)
  | rollback         -- restore pre-compact-pr verified snapshot (worktree + plan)
  | abandonRevision  -- archive, reset to published PR, notify reviewers
  | failRun          -- archive, mark run failed (publish draft if coded)
  deriving DecidableEq, Repr

structure Limits where
  tries : Stage → Nat
  maxReviewLoops : Nat
  maxReplans : Nat
  maxRounds : Nat

structure St where
  stage : Stage := .design
  iter : Nat := 0
  reviewLoops : Nat := 0
  replans : Nat := 0
  rev : Nat := 0
  verified : Bool := false
  deriving DecidableEq, Repr

def Stage.budget : Stage → Stage
  | .verify => .code
  | s => s

def Stage.loop : Stage → Bool
  | .design | .acceptance | .code | .verify => true
  | .compactPr | .publish | .watch | .done => false

def Stage.coded : Stage → Bool
  | .code | .verify | .compactPr => true
  | .design | .acceptance | .publish | .watch | .done => false

def afterPublish (L : Limits) (s : St) : Stage :=
  if s.rev < L.maxRounds then .watch else .done

def replan (L : Limits) (s : St) (target : Stage := .design) : St × Effect :=
  if s.replans < L.maxReplans then
    ({ s with stage := target, iter := 0, reviewLoops := 0, replans := s.replans + 1, verified := false }, .replan)
  else if 0 < s.rev then
    ({ s with stage := afterPublish L s, iter := 0, reviewLoops := 0 }, .abandonRevision)
  else
    ({ s with stage := if s.stage.coded then .publish else .done, iter := 0, reviewLoops := 0,
               verified := false }, .failRun)

def onTimeout (s : St) : St × Effect :=
  match s.stage with
  | .compactPr => ({ s with stage := .publish, iter := 0, verified := true }, .rollback)
  | .publish | .watch | .done => ({ s with stage := .done, iter := 0 }, .none)
  | _ =>
      if 0 < s.rev then
        ({ s with stage := .done, iter := 0, reviewLoops := 0 }, .abandonRevision)
      else
        ({ s with stage := if s.stage.coded then .publish else .done, iter := 0, reviewLoops := 0,
                   verified := false }, .failRun)

def step (L : Limits) (s : St) (o : Outcome) : St × Effect :=
  match s.stage, o with
  | _, .timeout => onTimeout s
  | .design, .ok => ({ s with stage := .acceptance, iter := 0 }, .none)
  | .acceptance, .ok => ({ s with stage := .code, iter := 0 }, .none)
  | .code, .ok => ({ s with stage := .verify }, .none)
  | .verify, .ok => ({ s with stage := .compactPr, iter := 0, verified := true }, .none)
  | .verify, .minor =>
      if s.reviewLoops = 0 ∧ 0 < L.maxReviewLoops then
        ({ s with stage := .code, iter := 0, reviewLoops := s.reviewLoops + 1, verified := false }, .none)
      else
        ({ s with stage := .compactPr, iter := 0, verified := true }, .none)
  | .verify, .critical =>
      if s.reviewLoops < L.maxReviewLoops then
        ({ s with stage := .code, iter := 0, reviewLoops := s.reviewLoops + 1, verified := false }, .none)
      else replan L s
  | .verify, .planDefect => replan L s .acceptance
  | .design, .fail | .acceptance, .fail | .code, .fail | .verify, .fail =>
      if s.iter + 1 < L.tries s.stage.budget then ({ s with stage := s.stage.budget, iter := s.iter + 1 }, .none)
      else replan L s
  | .design, _ | .acceptance, _ | .code, _ | .verify, _ => replan L s
  | .compactPr, .ok => ({ s with stage := .publish, iter := 0, verified := true }, .none)
  | .compactPr, .fail =>
      if s.iter + 1 < L.tries .compactPr then ({ s with stage := .compactPr, iter := s.iter + 1 }, .rollback)
      else ({ s with stage := .publish, iter := 0, verified := true }, .rollback)
  | .compactPr, _ => ({ s with stage := .publish, iter := 0, verified := true }, .rollback)
  | .publish, _ => ({ s with stage := afterPublish L s }, .none)
  | .watch, .feedback =>
      if s.rev < L.maxRounds then ({ stage := .design, rev := s.rev + 1 }, .none)
      else ({ s with stage := .done }, .none)
  | .watch, _ => ({ s with stage := .done }, .none)
  | .done, _ => (s, .none)

/-! ## Termination -/

def pot (L : Limits) (s : St) : Nat :=
  match s.stage with
  | .design => L.tries .design - s.iter + L.tries .acceptance + 2 * L.tries .code + 6
  | .acceptance => L.tries .acceptance - s.iter + 2 * L.tries .code + 5
  | .code => 2 * (L.tries .code - s.iter) + 4
  | .verify => 2 * (L.tries .code - s.iter) + 3
  | .compactPr => L.tries .compactPr - s.iter + 3
  | .publish => 2
  | .watch => 1
  | .done => 0

def replanRank (L : Limits) (s : St) : Nat :=
  if s.stage.loop then L.maxReplans - s.replans + 1 else 0

def measure (L : Limits) (s : St) : Nat × Nat × Nat × Nat :=
  (L.maxRounds - s.rev, replanRank L s, L.maxReviewLoops - s.reviewLoops, pot L s)

abbrev Lt : Nat × Nat × Nat × Nat → Nat × Nat × Nat × Nat → Prop :=
  Prod.Lex (· < ·) (Prod.Lex (· < ·) (Prod.Lex (· < ·) (· < ·)))

theorem replan_decreases (L : Limits) (s : St) (hl : s.stage.loop = true) (target : Stage := .design) :
    Lt (measure L (replan L s target).1) (measure L s) := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  cases stage <;> simp [Stage.loop] at hl <;>
    simp only [replan, afterPublish, Stage.coded, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def] <;>
    (repeat' split) <;> simp_all <;> omega

theorem onTimeout_decreases (L : Limits) (s : St) (h : s.stage ≠ .done) :
    Lt (measure L (onTimeout s).1) (measure L s) := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  cases stage <;> simp at h <;>
    simp only [onTimeout, Stage.coded, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def] <;>
    (repeat' split) <;> simp_all <;> omega

theorem step_decreases (L : Limits) (s : St) (o : Outcome) (h : s.stage ≠ .done) :
    Lt (measure L (step L s o).1) (measure L s) := by
  cases o with
  | timeout => exact onTimeout_decreases L s h
  | ok =>
      rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
      cases stage <;> simp at h <;>
        simp only [step, afterPublish, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def] <;>
        (repeat' split) <;> simp_all <;> omega
  | planDefect =>
      rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
      cases stage <;> simp at h <;> simp only [step]
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl .acceptance
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
      · simp only [afterPublish, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; split <;> simp_all <;> omega
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
  | redesign =>
      rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
      cases stage <;> simp at h <;> simp only [step]
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
      · simp only [afterPublish, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; split <;> simp_all <;> omega
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
  | feedback =>
      rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
      cases stage <;> simp at h <;> simp only [step]
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
      · simp only [afterPublish, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; split <;> simp_all <;> omega
      · by_cases hr : rev < L.maxRounds <;>
          simp only [hr, ↓reduceIte, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def] <;> simp_all <;> omega
  | minor =>
      rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
      cases stage <;> simp at h <;> simp only [step] <;>
        first | exact replan_decreases L _ rfl
              | (simp only [afterPublish, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; (repeat' split) <;> simp_all <;> omega)
  | critical =>
      rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
      cases stage <;> simp at h <;> simp only [step]
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · exact replan_decreases L _ rfl
      · by_cases hr : rloops < L.maxReviewLoops <;> simp only [hr, ↓reduceIte]
        · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
        · exact replan_decreases L _ rfl
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
      · simp only [afterPublish, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; split <;> simp_all <;> omega
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
  | fail =>
      rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
      cases stage <;> simp at h <;> simp only [step, Stage.budget]
      · by_cases hi : iter + 1 < L.tries .design <;> simp only [hi, ↓reduceIte]
        · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
        · exact replan_decreases L _ rfl
      · by_cases hi : iter + 1 < L.tries .acceptance <;> simp only [hi, ↓reduceIte]
        · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
        · exact replan_decreases L _ rfl
      · by_cases hi : iter + 1 < L.tries .code <;> simp only [hi, ↓reduceIte]
        · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
        · exact replan_decreases L _ rfl
      · by_cases hi : iter + 1 < L.tries .code <;> simp only [hi, ↓reduceIte]
        · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
        · exact replan_decreases L _ rfl
      · by_cases hi : iter + 1 < L.tries .compactPr <;> simp only [hi, ↓reduceIte]
        · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
        · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega
      · simp only [afterPublish, measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; split <;> simp_all <;> omega
      · simp only [measure, replanRank, Stage.loop, pot, Lt, Prod.lex_def]; simp_all <;> omega

def run (L : Limits) (env : Nat → Outcome) (n : Nat) (s : St) : List (St × Effect) :=
  if h : s.stage = .done then []
  else step L s (env n) :: run L env (n + 1) (step L s (env n)).1
termination_by measure L s
decreasing_by exact step_decreases L s (env n) h

theorem run_ends_done (L : Limits) (env : Nat → Outcome) (n : Nat) (s : St) (h : s.stage ≠ .done) :
    ∃ last, (run L env n s).getLast? = some last ∧ last.1.stage = .done := by
  rw [run]
  split
  · contradiction
  · by_cases hd : (step L s (env n)).1.stage = .done
    · refine ⟨step L s (env n), ?_, hd⟩
      rw [run]
      split
      · rfl
      · contradiction
    · obtain ⟨last, hl, hs⟩ := run_ends_done L env (n + 1) (step L s (env n)).1 hd
      exact ⟨last, by rw [List.getLast?_cons, hl]; rfl, hs⟩
termination_by measure L s
decreasing_by exact step_decreases L s (env n) h

/-! ## Loop limits and routing invariants -/

def Inv (L : Limits) (s : St) : Prop :=
  (s.stage.loop → s.iter < L.tries s.stage.budget) ∧
    (s.stage = .compactPr → s.iter < L.tries .compactPr ∧ s.verified = true) ∧
    s.reviewLoops ≤ L.maxReviewLoops ∧
    s.replans ≤ L.maxReplans ∧ s.rev ≤ L.maxRounds ∧ (s.stage = .watch → s.rev < L.maxRounds)

def Limits.ok (L : Limits) : Prop :=
  0 < L.tries .design ∧ 0 < L.tries .acceptance ∧ 0 < L.tries .code ∧ 0 < L.tries .compactPr

theorem inv_start (L : Limits) (h : L.ok) : Inv L {} := by
  simp_all [Inv, Limits.ok, Stage.loop, Stage.budget]

theorem inv_step (L : Limits) (s : St) (o : Outcome) (hL : L.ok) (h : Inv L s) : Inv L (step L s o).1 := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  unfold Limits.ok at hL
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, onTimeout, replan, afterPublish, hr, ↓reduceIte, Stage.coded] <;> (repeat' split) <;>
    simp_all [Inv, Stage.loop, Stage.budget] <;> omega

theorem verify_critical_loops_to_code (L : Limits) (s : St) (hs : s.stage = .verify)
    (hb : s.reviewLoops < L.maxReviewLoops) :
    step L s .critical = ({ s with stage := .code, iter := 0, reviewLoops := s.reviewLoops + 1, verified := false }, .none) := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  simp_all [step]

theorem verify_minor_loops_once (L : Limits) (s : St) (hs : s.stage = .verify)
    (h0 : s.reviewLoops = 0) (hb : 0 < L.maxReviewLoops) :
    step L s .minor = ({ s with stage := .code, iter := 0, reviewLoops := 1, verified := false }, .none) := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  simp_all [step]

theorem verify_minor_ignored_after_first_loop (L : Limits) (s : St) (hs : s.stage = .verify)
    (h1 : 0 < s.reviewLoops) :
    step L s .minor = ({ s with stage := .compactPr, iter := 0, verified := true }, .none) := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  have hne : rloops ≠ 0 := Nat.ne_of_gt h1
  simp_all [step]

theorem verify_plan_defect_routes_to_acceptance (L : Limits) (s : St) (hs : s.stage = .verify)
    (hb : s.replans < L.maxReplans) :
    step L s .planDefect =
      ({ s with stage := .acceptance, iter := 0, reviewLoops := 0, replans := s.replans + 1, verified := false }, .replan) := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  simp_all [step, replan]

theorem verify_ok_enters_compact_pr (L : Limits) (s : St) (hs : s.stage = .verify) :
    step L s .ok = ({ s with stage := .compactPr, iter := 0, verified := true }, .none) := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  simp_all [step]

theorem compact_pr_preserves_verified (L : Limits) (s : St) (o : Outcome)
    (hs : s.stage = .compactPr) (hv : s.verified = true) :
    (step L s o).1.verified = true := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  cases o <;> simp_all [step, onTimeout] <;> (repeat' split) <;> rfl

theorem compact_pr_never_loses_work (L : Limits) (s : St) (o : Outcome) (hs : s.stage = .compactPr) :
    (step L s o).2 = .none ∨ (step L s o).2 = .rollback := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  cases o <;> simp_all [step, onTimeout] <;> (repeat' split) <;> simp

theorem publish_verified (L : Limits) (s : St) (o : Outcome) (h : (step L s o).1.stage = .publish) :
    (step L s o).1.verified = true ↔ s.stage = .compactPr := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, onTimeout, replan, afterPublish, Stage.budget, Stage.coded, hr, ↓reduceIte] at h ⊢ <;>
    (repeat' split at h) <;> (repeat' split) <;> simp_all

theorem unverified_publish_fails_run (L : Limits) (s : St) (o : Outcome) (h : (step L s o).1.stage = .publish)
    (hv : (step L s o).1.verified = false) : (step L s o).2 = .failRun ∧ s.rev = 0 := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, onTimeout, replan, afterPublish, Stage.budget, Stage.coded, hr, ↓reduceIte] at h hv ⊢ <;>
    (repeat' split at h) <;> (repeat' split at hv) <;> (repeat' split) <;> simp_all <;> omega

theorem timeout_leaves_loop (L : Limits) (s : St) :
    (step L s .timeout).1.stage.loop = false := by
  rcases s with ⟨stage, iter, rloops, replans, rev, verified⟩
  cases stage <;> simp only [step, onTimeout, Stage.coded] <;> (repeat' split) <;> simp [Stage.loop]

/-! ## Baseline verdict kernel -/

inductive BaselineExpect | fail | pass | any
  deriving DecidableEq, Repr

inductive BaselineVerdict | fails | vacuous | guard | holds | broken | recorded
  deriving DecidableEq, Repr

def baselineVerdict (expect : BaselineExpect) (passed isGuard : Bool) : BaselineVerdict :=
  match expect with
  | .fail => if passed then (if isGuard then .guard else .vacuous) else .fails
  | .pass => if passed then .holds else .broken
  | .any => .recorded

theorem baseline_pass_on_fail_expect_is_vacuous_unless_guard :
    baselineVerdict .fail true false = .vacuous := rfl

theorem baseline_failed_guard_is_broken (g : Bool) :
    baselineVerdict .pass false g = .broken := rfl

/-! ## Session-lineage kernel

Before each agent launch the engine asks `resolveSession` whether to start `fresh`, resume the original design
session (`resumeDesign`, only from `design` on a replan), fork the design session into a new code session
(`forkDesign`, once per design revision), or resume the active code fork (`resumeCode`, on review feedback and
validation retries). Independent verifier stages (`acceptance`, `verify.review`, `compact-pr`, `learn`, `respond`)
always start `fresh`. `recordSession` updates the lineage after the launch, and `fallback` downgrades a failed
fork/resume (bounded by `fallback_progress`).
-/

inductive SessionStage where
  | design | acceptance | code | review | compactPr | learn | respond
  deriving DecidableEq, Repr

inductive SessionAction where
  | fresh | resumeDesign | forkDesign | resumeCode
  deriving DecidableEq, Repr

structure SessionSt where
  hasDesign : Bool := false
  designId : Nat := 0
  designRev : Nat := 0
  hasCode : Bool := false
  codeId : Nat := 0
  codeParentRev : Nat := 0
  deriving DecidableEq, Repr

def resolveSession (enabled : Bool) (st : SessionStage) (s : SessionSt) : SessionAction :=
  if !enabled then .fresh else
  match st with
  | .design => if s.hasDesign then .resumeDesign else .fresh
  | .code =>
      if s.hasCode && s.codeParentRev == s.designRev then .resumeCode
      else if s.hasDesign then .forkDesign else .fresh
  | _ => .fresh

def fallback (s : SessionSt) : SessionAction → SessionAction
  | .resumeCode => if s.hasDesign then .forkDesign else .fresh
  | _ => .fresh

def recordSession (st : SessionStage) (a : SessionAction) (ok : Bool) (newId : Nat) (s : SessionSt) : SessionSt :=
  match st with
  | .design =>
      if ok then { s with hasDesign := true, designId := if a = .resumeDesign then s.designId else newId,
                          designRev := s.designRev + 1 }
      else s
  | .code =>
      if ok then (if a = .resumeCode then s else { s with hasCode := true, codeId := newId, codeParentRev := s.designRev })
      else if a = .resumeCode ∨ a = .forkDesign then { s with hasCode := false }
      else s
  | _ => s

def SessionInv (s : SessionSt) : Prop :=
  s.hasCode = true → s.codeId ≠ s.designId ∧ s.codeParentRev ≤ s.designRev

def Fresh (n : Nat) (s : SessionSt) : Prop := n ≠ s.designId ∧ n ≠ s.codeId

def SessionAction.rank : SessionAction → Nat
  | .fresh => 0 | .forkDesign => 1 | .resumeDesign => 1 | .resumeCode => 2

theorem isolated_stages_always_fresh (e : Bool) (st : SessionStage) (s : SessionSt)
    (h : st ≠ .design ∧ st ≠ .code) : resolveSession e st s = .fresh := by
  cases e <;> cases st <;> simp_all [resolveSession]

theorem disabled_always_fresh (st : SessionStage) (s : SessionSt) : resolveSession false st s = .fresh := by
  simp [resolveSession]

theorem code_never_resumes_design (e : Bool) (s : SessionSt) :
    resolveSession e .code s ≠ .resumeDesign ∧ ∀ a, fallback s a ≠ .resumeDesign := by
  refine ⟨?_, fun a => ?_⟩
  · cases e <;> cases hc : s.hasCode <;> cases hd : s.hasDesign <;> simp [resolveSession, hc, hd] <;> split <;> simp
  · cases a <;> simp [fallback] <;> (repeat' split) <;> simp

theorem fallback_progress (s : SessionSt) (a : SessionAction) (h : a ≠ .fresh) :
    (fallback s a).rank < a.rank := by
  cases a <;> cases hd : s.hasDesign <;> simp_all [fallback, SessionAction.rank]

theorem design_intact_outside_design (st : SessionStage) (a : SessionAction) (ok : Bool) (n : Nat) (s : SessionSt)
    (h : st ≠ .design) :
    (recordSession st a ok n s).hasDesign = s.hasDesign ∧ (recordSession st a ok n s).designId = s.designId ∧
      (recordSession st a ok n s).designRev = s.designRev := by
  cases st <;> simp_all [recordSession] <;> (repeat' split) <;> simp

theorem inv_record (st : SessionStage) (a : SessionAction) (ok : Bool) (n : Nat) (s : SessionSt)
    (hi : SessionInv s) (hf : Fresh n s) : SessionInv (recordSession st a ok n s) := by
  rcases s with ⟨hd, did, drev, hc, cid, cpr⟩
  unfold Fresh at hf
  cases st <;> cases ok <;> cases a <;> cases hc <;> simp_all [recordSession, SessionInv] <;> omega

theorem code_reuses_fork_within_design_rev (s : SessionSt) (hc : s.hasCode = true)
    (hr : s.codeParentRev = s.designRev) : resolveSession true .code s = .resumeCode := by
  simp [resolveSession, hc, hr]

theorem replan_reuses_original_design (s : SessionSt) (hd : s.hasDesign = true) :
    resolveSession true .design s = .resumeDesign := by
  simp [resolveSession, hd]

theorem code_reforks_after_design_replan (a : SessionAction) (n : Nat) (s : SessionSt) (hi : SessionInv s) :
    (recordSession .design a true n s).designRev = s.designRev + 1 ∧
      resolveSession true .code (recordSession .design a true n s) = .forkDesign := by
  rcases s with ⟨hd, did, drev, hc, cid, cpr⟩
  unfold SessionInv at hi
  cases hc <;> simp_all [recordSession, resolveSession] <;> omega

theorem failed_fork_preserves_design (n : Nat) (s : SessionSt) :
    let t := recordSession .code .forkDesign false n s
    t.hasDesign = s.hasDesign ∧ t.designId = s.designId ∧ t.designRev = s.designRev ∧ SessionInv t := by
  simp [recordSession, SessionInv]

def SessionSt.invB (s : SessionSt) : Bool := !s.hasCode || (s.codeId != s.designId && s.codeParentRev ≤ s.designRev)

def trace : List (SessionStage × Nat) :=
  [(.design, 1), (.acceptance, 2), (.code, 3), (.review, 4), (.code, 5), (.design, 6), (.acceptance, 7), (.code, 8)]

def runTrace : List (SessionStage × Nat) → SessionSt → List (SessionAction × SessionSt)
  | [], _ => []
  | (st, n) :: rest, s =>
      let a := resolveSession true st s
      let t := recordSession st a true n s
      (a, t) :: runTrace rest t

theorem end_to_end_trace :
    (runTrace trace {}).map (·.1) =
      [.fresh, .fresh, .forkDesign, .fresh, .resumeCode, .resumeDesign, .fresh, .forkDesign] ∧
    (runTrace trace {}).all (fun p => p.2.invB) = true ∧
    (runTrace trace {}).getLast? = some (.forkDesign, ⟨true, 1, 2, true, 8, 2⟩) ∧
    ((runTrace trace {})[2]?).map (·.2.codeId) = some 3 := by
  decide

/-! ## Grid for differential testing against `factory/control.py` and `factory/guardrails.py` -/

def Stage.name : Stage → String
  | .design => "design" | .acceptance => "acceptance" | .code => "code" | .verify => "verify"
  | .compactPr => "compact-pr" | .publish => "publish" | .watch => "watch" | .done => "done"

def Outcome.name : Outcome → String
  | .ok => "ok" | .fail => "fail" | .minor => "minor" | .critical => "critical"
  | .planDefect => "plan_defect" | .redesign => "redesign" | .feedback => "feedback" | .timeout => "timeout"

def Effect.name : Effect → String
  | .none => "none" | .replan => "replan" | .rollback => "rollback"
  | .abandonRevision => "abandon_revision" | .failRun => "fail_run"

def St.show (s : St) : String :=
  s!"{s.stage.name} {s.iter} {s.reviewLoops} {s.replans} {s.rev} {s.verified}"

def BaselineExpect.str : BaselineExpect → String
  | .fail => "fail" | .pass => "pass" | .any => "any"

def BaselineVerdict.str : BaselineVerdict → String
  | .fails => "fails" | .vacuous => "vacuous" | .guard => "guard"
  | .holds => "holds" | .broken => "broken" | .recorded => "recorded"

def SessionStage.name : SessionStage → String
  | .design => "design" | .acceptance => "acceptance" | .code => "code" | .review => "review"
  | .compactPr => "compact-pr" | .learn => "learn" | .respond => "respond"

def SessionAction.name : SessionAction → String
  | .fresh => "fresh" | .resumeDesign => "resume_design" | .forkDesign => "fork_design" | .resumeCode => "resume_code"

def SessionSt.show (s : SessionSt) : String :=
  s!"{s.hasDesign} {s.designId} {s.designRev} {s.hasCode} {s.codeId} {s.codeParentRev}"

def grid : List String := Id.run do
  let mut out := []
  for (td, ta, tc, tm, mrl, mr, mo) in [(1, 1, 1, 1, 0, 0, 0), (2, 2, 2, 2, 2, 2, 2), (2, 1, 1, 2, 1, 1, 2)] do
    let L : Limits := ⟨fun | .design => td | .acceptance => ta | .code => tc | .compactPr => tm | _ => 0, mrl, mr, mo⟩
    for stage in [Stage.design, .acceptance, .code, .verify, .compactPr, .publish, .watch, .done] do
      for iter in List.range 3 do
        for rloops in List.range 3 do
          for replans in List.range 3 do
            for rev in List.range 3 do
              for verified in [false, true] do
                for o in [Outcome.ok, .fail, .minor, .critical, .planDefect, .redesign, .feedback, .timeout] do
                  let s : St := ⟨stage, iter, rloops, replans, rev, verified⟩
                  let (t, e) := step L s o
                  out := s!"step {td} {ta} {tc} {tm} {mrl} {mr} {mo} {s.show} {o.name} -> {t.show} {e.name}" :: out
  for exp in [BaselineExpect.fail, .pass, .any] do
    for p in [false, true] do
      for g in [false, true] do
        let bStr (b : Bool) := if b then "true" else "false"
        out := s!"baseline {exp.str} {bStr p} {bStr g} -> {(baselineVerdict exp p g).str}" :: out
  let stages := [SessionStage.design, .acceptance, .code, .review, .compactPr, .learn, .respond]
  let actions := [SessionAction.fresh, .resumeDesign, .forkDesign, .resumeCode]
  for en in [false, true] do
    for st in stages do
      for hd in [false, true] do
        for drev in List.range 3 do
          for hc in [false, true] do
            for cpr in List.range 3 do
              let s : SessionSt := { hasDesign := hd, designRev := drev, hasCode := hc, codeId := 1, codeParentRev := cpr }
              out := s!"session-resolve {en} {st.name} {hd} {drev} {hc} {cpr} -> {(resolveSession en st s).name}" :: out
  for st in stages do
    for a in actions do
      for ok in [false, true] do
        for n in List.range 3 do
          for hd in [false, true] do
            for did in List.range 2 do
              for drev in List.range 3 do
                for hc in [false, true] do
                  for cid in List.range 2 do
                    for cpr in List.range 3 do
                      let s : SessionSt := ⟨hd, did, drev, hc, cid, cpr⟩
                      out := s!"session-record {st.name} {a.name} {ok} {n} {s.show} -> {(recordSession st a ok n s).show}" :: out
  for a in actions do
    for hd in [false, true] do
      let s : SessionSt := { hasDesign := hd, hasCode := true, codeId := 1 }
      out := s!"session-fallback {a.name} {hd} -> {(fallback s a).name}" :: out
  return out.reverse

end Factory

def main : IO Unit := do
  for line in Factory.grid do IO.println line
