## Mobile base

The differential drive takes a `chassis` twist [vx, wz] with body-frame forward velocity in m/s and yaw rate in rad/s. Positive yaw turns counterclockwise. A velocity target persists during inference and arm motion until replaced or reset. A zero velocity target requests a stop. {speeds}
