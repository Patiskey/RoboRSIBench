## UR5e with dexterous hand and pipette for {robots}

Use the published joint position group for this robot. The first six joints control the UR5e arm. The remaining channels control the hand in the listed order. The thumb actuates the pipette plunger. These are joint targets, with no single open/closed gripper value. The wrist link and the pipette tip are distinct frames. If a wrist pose is published, its seven values are environment [x, y, z, qw, qx, qy, qz] in meters with a unit quaternion. Use the robot's own tip-to-wrist transform when supplied.
