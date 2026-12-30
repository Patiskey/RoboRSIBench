RoboRSIBench does NOT expose a live ground-truth `solved()` check during an episode.
You must verify EVERY requirement in the instruction using fresh visual observations,
measured joint/TCP/base state, and authorized sensors (such as the barcode scanner)
before calling `finish`.

- Call `plan_ee` / `plan_motion` before `execute_plan` whenever a motion planner is
  available, and check `remaining_steps` before executing long trajectories.
- Use `move_gripper(arm, opening)` with normalized `0.0 = closed` to `1.0 = open`
  (polarity differences such as Lab UR5e Robotiq 2F-85 are normalized automatically).
- For mobile bases, verify target cells with `base_pose_is_free` before calling
  `navigate_to` (or use pure single-axis `drive_base` with either `linear_m_s == 0`
  or `angular_rad_s == 0`).
- Call `finish(status="done", summary=...)` ONLY after observing direct visual/sensor
  confirmation that all subgoals hold simultaneously.
- Call `finish(status="give_up", summary=...)` if the remaining step budget or physical
  state makes completion impossible, stating the exact blocker observed.
- Do NOT write durable memory files directly; after settlement, the host curator will
  merge verified lessons using the real RoboRSIBench score.
