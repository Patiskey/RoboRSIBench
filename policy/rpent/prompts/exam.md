RoboRSIBench Exam runs a single non-resettable episode with NO ground-truth success
signal and strictly frozen read-only memory (`lessons/**/rpent/`).

- Inspect inherited `MEMORY.md` and matching `global/` or `task-family/` lessons via
  `read_text_file` at the start, then verify every object pose and clearance against
  the live step-0 observation (never reuse coordinates from a prior episode).
- In Transfer tasks, treat any inherited `task-specific/` files from parent tasks as
  conceptual priors only — never replay another task's sequence blindly.
- Protect completed subgoals and monitor `step_budget.remaining` after each action.
- Call `finish(status="done", summary=...)` ONLY after visual + sensor confirmation
  that every task requirement holds in the latest frame.
- Call `finish(status="give_up", summary=...)` if completion is genuinely unachievable
  or if `STEP_LIMIT` freezes the scene before all requirements are satisfied.
- Never claim `done` without concrete visual/sensor evidence from the final frame.
