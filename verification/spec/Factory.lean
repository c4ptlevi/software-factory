/-!
# The software-factory controller

`step` is every decision the factory loop makes. `factory/control.py` mirrors it and `tests/test_control.py` checks
the two agree on every state of a grid (`main` prints Lean's side); the driver in `factory/orchestrator.py` only runs
the current stage, feeds its outcome to `step` and performs the returned `Effect`.

An agent stage (design, verify, code) is attempted, checked by the factory, and on `fail` resumed with the factory's
report while its attempts last; then the factory re-plans, and when the re-plan budget is spent it gives up.
Nothing here depends on what the agents do: the theorems hold for every sequence of outcomes.
-/
namespace Factory

inductive Stage where
  | design | verify | code | publish | watch | wrapup | done
  deriving DecidableEq, Repr

inductive Outcome where
  | ok        -- the stage reached its goal, as checked by the factory
  | fail      -- it did not; resuming the agent with the factory's report may fix it
  | redesign  -- the design itself is wrong: validation falsified an assumption, or the verifier found it unverifiable
  | feedback  -- watch: a reviewer asked for a change
  deriving DecidableEq, Repr

/-- What the driver does besides moving to the next stage. -/
inductive Effect where
  | none
  | replan           -- archive the attempt, reset the branch to the round's base, design again
  | abandonRevision  -- archive, reset to the published PR, tell the reviewers the change could not be verified
  | failRun          -- archive, mark the run failed (a draft PR shows the unverified code, if there is code)
  deriving DecidableEq, Repr

structure Limits where
  tries : Stage → Nat  -- attempts per plan of each agent stage
  maxReplans : Nat     -- returns to design per round
  maxRounds : Nat      -- PR revision rounds (0: the PR is not watched)

structure St where
  stage : Stage := .design
  iter : Nat := 0           -- failed attempts of the current agent stage
  replans : Nat := 0        -- replans in the current round
  rev : Nat := 0            -- revision round (0 = the original task)
  verified : Bool := false  -- the code passed validation and nothing was redesigned since
  deriving DecidableEq, Repr

def Stage.agent : Stage → Bool
  | .design | .verify | .code => true
  | _ => false

/-- Watch the PR only while a revision round can still follow it. -/
def afterPublish (L : Limits) (s : St) : Stage :=
  if s.rev < L.maxRounds then .watch else .wrapup

/-- A stage that cannot reach its goal: back to design while the round's re-plan budget lasts. Otherwise give up:
a revision round reverts to the published PR; the original round publishes its unverified code as a draft if it got
as far as code, else just wraps up. -/
def replan (L : Limits) (s : St) : St × Effect :=
  if s.replans < L.maxReplans then
    ({ s with stage := .design, iter := 0, replans := s.replans + 1, verified := false }, .replan)
  else if 0 < s.rev then
    ({ s with stage := afterPublish L s, iter := 0 }, .abandonRevision)
  else
    ({ s with stage := if s.stage = .code then .publish else .wrapup, iter := 0, verified := false }, .failRun)

def step (L : Limits) (s : St) (o : Outcome) : St × Effect :=
  match s.stage, o with
  | .design, .ok => ({ s with stage := .verify, iter := 0 }, .none)
  | .verify, .ok => ({ s with stage := .code, iter := 0 }, .none)
  | .code, .ok => ({ s with stage := .publish, iter := 0, verified := true }, .none)
  | .design, .fail | .verify, .fail | .code, .fail =>
      if s.iter + 1 < L.tries s.stage then ({ s with iter := s.iter + 1 }, .none) else replan L s
  | .design, _ | .verify, _ | .code, _ => replan L s
  | .publish, _ => ({ s with stage := afterPublish L s }, .none)
  | .watch, .feedback =>
      if s.rev < L.maxRounds then ({ stage := .design, rev := s.rev + 1 }, .none)
      else ({ s with stage := .wrapup }, .none)
  | .watch, _ => ({ s with stage := .wrapup }, .none)
  | .wrapup, _ => ({ s with stage := .done }, .none)
  | .done, _ => (s, .none)

/-! ## Termination: a lexicographic measure that every step decreases -/

def pot (L : Limits) (s : St) : Nat :=
  match s.stage with
  | .design => L.tries .design - s.iter + L.tries .verify + L.tries .code + 6
  | .verify => L.tries .verify - s.iter + L.tries .code + 5
  | .code => L.tries .code - s.iter + 4
  | .publish => 3
  | .watch => 2
  | .wrapup => 1
  | .done => 0

def measure (L : Limits) (s : St) : Nat × Nat × Nat :=
  (L.maxRounds - s.rev, L.maxReplans - s.replans, pot L s)

/-- The lexicographic order `termination_by` uses for `Nat × Nat × Nat`. -/
abbrev Lt : Nat × Nat × Nat → Nat × Nat × Nat → Prop := Prod.Lex (· < ·) (Prod.Lex (· < ·) (· < ·))

theorem step_decreases (L : Limits) (s : St) (o : Outcome) (h : s.stage ≠ .done) :
    Lt (measure L (step L s o).1) (measure L s) := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;> simp at h <;>
    simp only [step, replan, afterPublish, hr, ↓reduceIte, measure, pot, Lt, Prod.lex_def] <;> (repeat' split) <;>
    simp_all <;> omega

/-- The run under any outcome sequence `env` (the agents, tests and reviewers): the list of steps taken.
Lean accepts this definition only because `step_decreases` proves it terminates. -/
def run (L : Limits) (env : Nat → Outcome) (n : Nat) (s : St) : List (St × Effect) :=
  if h : s.stage = .done then []
  else step L s (env n) :: run L env (n + 1) (step L s (env n)).1
termination_by measure L s
decreasing_by exact step_decreases L s (env n) h

/-- Every run ends in `done`, whatever the agents, tests and reviewers do. -/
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

/-! ## Loop limits -/

/-- At most `tries` attempts per agent stage and plan, `maxReplans` replans per round, `maxRounds` revisions, and
the PR is watched only while another revision round is allowed. -/
def Inv (L : Limits) (s : St) : Prop :=
  (s.stage.agent → s.iter < L.tries s.stage) ∧ s.replans ≤ L.maxReplans ∧ s.rev ≤ L.maxRounds ∧
    (s.stage = .watch → s.rev < L.maxRounds)

def Limits.ok (L : Limits) : Prop := 0 < L.tries .design ∧ 0 < L.tries .verify ∧ 0 < L.tries .code

theorem inv_start (L : Limits) (h : L.ok) : Inv L {} := by
  simp_all [Inv, Limits.ok, Stage.agent]

theorem inv_step (L : Limits) (s : St) (o : Outcome) (hL : L.ok) (h : Inv L s) : Inv L (step L s o).1 := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  unfold Inv Limits.ok at *
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, replan, afterPublish, hr, ↓reduceIte, Stage.agent] <;> (repeat' split) <;>
    simp_all <;> omega

/-! ## Routing -/

/-- A failing agent stage is resumed while its attempts last. -/
theorem fail_retries (L : Limits) (s : St) (hs : s.stage.agent) (hi : s.iter + 1 < L.tries s.stage) :
    step L s .fail = ({ s with iter := s.iter + 1 }, .none) := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  cases stage <;> simp_all [step, Stage.agent]

/-- A stage that cannot reach its goal loops back to design while the replan budget lasts. -/
theorem failure_replans (L : Limits) (s : St) (o : Outcome) (ho : o ≠ .ok) (hs : s.stage.agent)
    (hi : o = .fail → L.tries s.stage ≤ s.iter + 1) (hb : s.replans < L.maxReplans) :
    (step L s o).1.stage = .design ∧ (step L s o).2 = .replan := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  cases stage <;> cases o <;> simp only [Stage.agent] at hs <;> simp only [step, replan] <;> (repeat' split) <;>
    simp_all <;> omega

/-- The factory gives up only when the round's replan budget is spent; it abandons a revision round, and fails
the run only in the original round. -/
theorem give_up (L : Limits) (s : St) (o : Outcome)
    (h : (step L s o).2 = .abandonRevision ∨ (step L s o).2 = .failRun) :
    L.maxReplans ≤ s.replans ∧ ((step L s o).2 = .abandonRevision ↔ 0 < s.rev) := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, replan, afterPublish, hr, ↓reduceIte] at h ⊢ <;> (repeat' split at h) <;> (repeat' split) <;>
    simp_all <;> omega

/-- A PR is published as verified exactly when the code just passed validation. -/
theorem publish_verified (L : Limits) (s : St) (o : Outcome) (h : (step L s o).1.stage = .publish) :
    (step L s o).1.verified = true ↔ s.stage = .code ∧ o = .ok := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, replan, afterPublish, hr, ↓reduceIte] at h ⊢ <;> (repeat' split at h) <;> (repeat' split) <;>
    simp_all

/-- Unverified code is published only when the original round fails (so a revision round never touches the PR
with unverified code). -/
theorem unverified_publish_fails_run (L : Limits) (s : St) (o : Outcome) (h : (step L s o).1.stage = .publish)
    (hv : (step L s o).1.verified = false) : (step L s o).2 = .failRun ∧ s.rev = 0 := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, replan, afterPublish, hr, ↓reduceIte] at h hv ⊢ <;> (repeat' split at h) <;>
    (repeat' split at hv) <;> (repeat' split) <;> simp_all <;> omega

/-- Only reviewer feedback on the PR starts a revision round, and it starts from a fresh design. -/
theorem revision_from_feedback (L : Limits) (s : St) (o : Outcome) (h : (step L s o).1.rev ≠ s.rev) :
    s.stage = .watch ∧ o = .feedback ∧ (step L s o).1 = { stage := .design, rev := s.rev + 1 } := by
  rcases s with ⟨stage, iter, replans, rev, verified⟩
  cases stage <;> cases o <;> by_cases hr : rev < L.maxRounds <;>
    simp only [step, replan, afterPublish, hr, ↓reduceIte] at h ⊢ <;> (repeat' split at h) <;> (repeat' split) <;>
    simp_all

/-! ## Grid for the differential test against `factory/control.py` -/

def Stage.name : Stage → String
  | .design => "design" | .verify => "verify" | .code => "code" | .publish => "publish"
  | .watch => "watch" | .wrapup => "wrapup" | .done => "done"

def Outcome.name : Outcome → String
  | .ok => "ok" | .fail => "fail" | .redesign => "redesign" | .feedback => "feedback"

def Effect.name : Effect → String
  | .none => "none" | .replan => "replan" | .abandonRevision => "abandon_revision" | .failRun => "fail_run"

def St.show (s : St) : String :=
  s!"{s.stage.name} {s.iter} {s.replans} {s.rev} {s.verified}"

def grid : List String := Id.run do
  let mut out := []
  for (td, tv, tc, mr, mo) in [(1, 1, 1, 0, 0), (3, 2, 2, 2, 2), (2, 3, 1, 1, 3)] do
    let L : Limits := ⟨fun | .design => td | .verify => tv | .code => tc | _ => 0, mr, mo⟩
    for stage in [Stage.design, .verify, .code, .publish, .watch, .wrapup, .done] do
      for iter in List.range 4 do
        for replans in List.range 3 do
          for rev in List.range 4 do
            for verified in [false, true] do
              for o in [Outcome.ok, .fail, .redesign, .feedback] do
                let s : St := ⟨stage, iter, replans, rev, verified⟩
                let (t, e) := step L s o
                out := s!"{td} {tv} {tc} {mr} {mo} {s.show} {o.name} -> {t.show} {e.name}" :: out
  return out.reverse

end Factory

def main : IO Unit := do
  for line in Factory.grid do IO.println line
