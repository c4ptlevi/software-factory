# Design (excerpt)

| id | kind | text |
|---|---|---|
| R1 | must requirement | Within one 60 s window a client never gets more than `limit` accepted `shorten()` calls |
| R2 | must requirement | A new window resets the client's count |
| A1 | implementation assumption | `Limiter.allow` behaves like the Lean model `step` |
| A2 | domain assumption | The clock is monotonic, whole seconds |
| D1 | decision | Fixed window of `WINDOW_SEC = 60` seconds, counts per (client, floor(t / 60)) |
| D2 | decision | Over-limit calls raise `RateLimited` |

Proof: `Spec.R1_window_bound` and `Spec.R2_window_reset` kernel-checked (Lean 4), trusting A1, A2.
Evidence: E1 unit tests (R1, R2), E2 differential test vs model (A1, D1) on 2000 cases, E3 fake-clock property test (A2, R2).
Out of scope: distributed / multi-process rate limiting.
