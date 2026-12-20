## ALOHA AgileX mobile base

- This variant adds a differential-drive chassis. The published chassis control
  uses body-frame forward velocity and yaw rate. Plan turns and clearances for
  the chassis footprint as well as the arms.
- Follow the current session's `velocity_limits` from the explored map. Slow down
  near obstacles and counters. Brake early and confirm the chassis has stopped
  before moving the arms.
- For the supermarket crate transfer (`supermarket.A_transfer_crate`), clear segments
  can use reference speeds of `1.5 m/s` for straight travel and `0.8 rad/s` for
  in-place turns. That task has limits of `2.0 m/s` and `1.0 rad/s`.
