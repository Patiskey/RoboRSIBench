## ALOHA arm frames for {robots}

The 7D end-effector link pose is [x, y, z, qw, qx, qy, qz] in the environment frame, with position in meters and a unit quaternion. A published `<arm>_ee` action appends the gripper opening as its eighth value. Its local +X points along the fingers, +Y spans the jaw opening and +Z points toward the wrist-camera side. The nominal tool center is 0.146 m along local +X. When available, apply the published transform `T_env_ee = T_env_tcp @ tcp2ee`. The calibrated gripper opening runs from 0 (closed) to 1 (open). Measured values can extend beyond those endpoints.
