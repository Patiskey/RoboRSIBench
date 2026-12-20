"""World-owned mapping and control. Only disclosed cells and measured poses leave this service."""

import base64
import math
from dataclasses import dataclass

from .grid import ExploredGrid


def planar(pose):
    x, y, z, w = pose[3:]
    return [*pose[:2], math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))]


@dataclass
class Lane:
    grid: ExploredGrid
    frame: int = -1


class Navigation:
    def __init__(self):
        self.lanes = {}
        self.maps = {}
        self.camera = None
        self.robot = None

    def close(self):
        self.reset_episode()
        self.maps.clear()

    def reset_episode(self):
        self.lanes.clear()

    def setup(self, robot, camera, *, maps, camera_size):
        self.close()
        self.maps = dict(maps)
        self.camera_size = camera_size
        self.camera, self.robot = camera, robot

    def read(self, obs, env, key):
        return obs.read(key, env_ids=(env,))[0]

    def pose(self, obs, env):
        return self.read(obs, env, f"robot/{self.robot}/chassis/pose").tolist()

    def update(self, obs, env, frame):
        from roboevolve.scene.sensor.sensors.utils.composite import optical_rotation

        mobile = obs.metadata["robots"][self.robot]["mobile_base"]
        if not self.camera or not mobile:
            raise ValueError("Navigation requires a mobile base and a head camera")
        pose = self.pose(obs, env)
        if env not in self.maps:
            raise ValueError("No static scene geometry for this explored map")
        lane = self.lanes.get(env)
        if lane is None:
            floor, radius = self.maps[env]
            lane = self.lanes[env] = Lane(ExploredGrid(floor, radius))
        if lane.frame == frame:
            return lane
        prefix = f"sensor/{self.camera}/"
        origin = self.read(obs, env, f"robot/{self.robot}/origin/env")
        eye = (self.read(obs, env, prefix + "pos_w") - origin).cpu().numpy()
        rotation = (
            optical_rotation(self.read(obs, env, prefix + "quat_w_world")).cpu().numpy()
        )
        k = self.read(obs, env, prefix + "intrinsic_matrices").cpu().numpy()
        width, height = self.camera_size
        hfov = 2 * math.atan(width / (2 * k[0, 0]))
        vfov = 2 * math.atan(height / (2 * k[1, 1]))
        lane.grid.reveal(pose[:2], eye, rotation[:, 2], hfov, vfov)
        lane.frame = frame
        return lane

    def map(self, obs, args):
        (env,) = args["env_ids"]
        lane = self.update(obs, env, args["frame"])
        info, png = lane.grid.packet(planar(self.pose(obs, env)))
        mobile = obs.metadata["robots"][self.robot]["mobile_base"]
        return dict(
            **info,
            frame=args["frame"],
            image_png=base64.b64encode(png).decode(),
            velocity_limits=self.limits(mobile),
        )

    @staticmethod
    def limits(mobile):
        control = mobile.get("control", {})
        return dict(
            linear_m_s=control.get("max_linear", 0.22),
            angular_rad_s=control.get("max_angular", 0.7),
        )

    @classmethod
    def validate_velocity(cls, mobile, values):
        limits = cls.limits(mobile)
        vx, wz = values
        if abs(vx) > limits["linear_m_s"] + 1e-6 or abs(wz) > limits["angular_rad_s"] + 1e-6:
            raise ValueError("Velocity exceeds the published robot limits")
