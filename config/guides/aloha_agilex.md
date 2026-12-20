## ALOHA AgileX arms and cameras

- Fixed and mobile ALOHA AgileX share these arm and camera conventions. The kitchen
  RGB profile uses `head_camera`, `left_camera`, and `right_camera` for the head
  and two wrist views. Use the session's delivered camera list to find available views.
- The gripper TCP is `+0.146 m` along `ee_link` `+X`. The `+X` axis points along
  the fingers, `+Y` is the jaw opening axis, and `+Z` points toward the
  wrist-camera side. Read the actual transform from `arm_frames[arm].tcp2ee`.
- For a front approach into a shelf or a lateral grasp on a crate, keep the fingers
  horizontal with `+Z` up. For a top-down approach, pitch the fingers downward
  by `+pi/2` around local `+Y`.
- The nominal control frame is `1/30` s at 30 Hz. Use the observed
  `control_dt_s` to compute the duration of a command.
