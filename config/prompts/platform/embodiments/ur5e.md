## UR5e with Robotiq 2F-85 for {robots}

Use the six arm joints and the gripper driver in the published joint order. For joint position targets the driver is 0 rad open and 0.8 rad closed. The measured gripper opening, when available, uses the opposite convention, 0 closed and 1 open.

A published 7D arm pose describes the EE link in the environment frame as [x, y, z, qw, qx, qy, qz] in meters with a unit quaternion. In the pinch frame +Z points toward the fingertips and Y spans the jaws. Use the published transform T_env_ee = T_env_tcp @ tcp2ee to convert a pinch target to a link pose. A pose observation alone does not enable Cartesian control.
