"""Validate native Action streams at the socket boundary and select one lane frame."""

import math
from dataclasses import dataclass


def _rows(values):
    if not isinstance(values, list) or not values:
        raise ValueError("Expected a non-empty Action stream")
    if not isinstance(values[0], list):
        return [values], 1
    if values[0] and isinstance(values[0][0], list):
        if any(not isinstance(row, list) or len(row) != 1 for row in values):
            raise ValueError("Each policy controls exactly one env")
        return [row[0] for row in values], 3
    return values, 2


def requested_steps(args):
    if "steps" in args:
        return args["steps"]

    def length(values):
        return len(values) if isinstance(values, list) and values and isinstance(values[0], list) else 1

    groups = args.get("groups")
    if isinstance(groups, dict):
        return max((length(g.get("values")) for g in groups.values() if isinstance(g, dict)), default=1)
    return length(args.get("qpos"))


def native_action_types(joints, mobile):
    groups = {"joint": {"qpos": joints, "qvel": joints}}
    if mobile:
        groups["chassis"] = {"twist": 2}
    return groups


@dataclass
class ActionStream:
    groups: dict
    length: int
    steps: int

    @classmethod
    def parse(cls, args, *, joints, mobile, ee_arms=(), action_types=None):
        if "groups" in args:
            if set(args) - {"groups", "steps"}:
                raise ValueError("Use groups or qpos/valid_mask")
            groups = args["groups"]
        else:
            if set(args) - {"qpos", "valid_mask", "steps"}:
                raise ValueError("Expected qpos and optional valid_mask or steps")
            groups = {
                "joint": {"values": args.get("qpos"), "mask": args.get("valid_mask")}
            }
        native = action_types or native_action_types(joints, mobile)
        ee_groups = {f"{arm}_ee" for arm in ee_arms}
        if (
            not isinstance(groups, dict)
            or not groups
            or groups.keys() - (native.keys() | ee_groups)
        ):
            raise ValueError("Expected a published action group")
        if "joint" in groups and ee_groups.intersection(groups):
            raise ValueError("Joint and EE commands cannot target the same frame")
        if len({name.rpartition("/")[0] for name in groups}) > 1:
            raise ValueError("An action stream targets one robot; send each robot's targets separately")
        streams = {}
        length = 0
        for name, group in groups.items():
            if not isinstance(group, dict) or group.keys() - {
                "values",
                "mask",
                "action_type",
            }:
                raise ValueError("Expected group values and optional mask/action_type")
            types = {"pose": 8} if name in ee_groups else native[name]
            kind = group.get("action_type", next(iter(types)))
            if not isinstance(kind, str) or kind not in types:
                raise ValueError(f"Unsupported {name} control type for this robot")
            if mobile and name == "chassis" and kind != "twist":
                raise ValueError("Mobile chassis actions require a body-frame twist")
            rows, rank = _rows(group.get("values"))
            width = types[kind]
            if width is None and isinstance(rows[0], list):
                width = len(rows[0])
            if any(
                not isinstance(row, list)
                or not row
                or len(row) != width
                or any(
                    type(x) not in (float, int)
                    or not -3.4028234e38 <= x <= 3.4028234e38
                    for x in row
                )
                for row in rows
            ):
                raise ValueError(
                    f"Invalid {name} dimensions or non-finite float32 target"
                )
            if name in ee_groups:
                if group.get("mask") is not None:
                    raise ValueError("Omit an EE arm group to leave it unchanged")
                for row in rows:
                    if math.hypot(*row[3:7]) < 1e-8 or not 0 <= row[7] <= 1:
                        raise ValueError(
                            "EE requires a nonzero wxyz rotation and gripper in [0, 1]"
                        )
            mask = None
            if group.get("mask") is not None:
                mask, mask_rank = _rows(group["mask"])
                if (
                    rank != mask_rank
                    or len(mask) != len(rows)
                    or any(
                        not isinstance(m, list)
                        or len(m) != len(row)
                        or any(type(x) is not bool for x in m)
                        for m, row in zip(mask, rows)
                    )
                ):
                    raise ValueError(
                        "Mask must match the values shape and contain booleans"
                    )
            if kind == "twist" and mask and any(any(v != row[0] for v in row) for row in mask):
                raise ValueError("Twist mask must select the whole chassis")
            if name == "chassis" and kind == "pose":
                rows = [list(row) for row in rows]
                for i, row in enumerate(rows):
                    if mask and not all(x == mask[i][0] for x in mask[i]):
                        raise ValueError("Chassis mask must select a whole pose")
                    if mask is None or mask[i][0]:
                        qx, qy, qz, qw = row[3], row[4], row[5], row[6]
                        norm = math.hypot(qx, qy, qz, qw)
                        if abs(norm - 1) > 1e-2:
                            raise ValueError(
                                "Expected normalized planar xyzw chassis rotation"
                            )
                        ux, uy, uz, uw = qx / norm, qy / norm, qz / norm, qw / norm
                        if max(abs(ux), abs(uy)) > 2e-2:
                            raise ValueError(
                                "Expected normalized planar xyzw chassis rotation"
                            )
                        if max(abs(qx), abs(qy)) > 1e-4 or abs(norm - 1) > 1e-4:
                            yaw = math.atan2(
                                2.0 * (uw * uz + ux * uy),
                                1.0 - 2.0 * (uy * uy + uz * uz),
                            )
                            row[3] = 0.0
                            row[4] = 0.0
                            row[5] = math.sin(yaw / 2.0)
                            row[6] = math.cos(yaw / 2.0)
            streams[name] = (rows, mask, kind)
            length = max(length, len(rows))
        steps = args.get("steps", length)
        if type(steps) is not int or steps < 1 or (length > 1 and steps != length):
            raise ValueError(
                "steps must be positive and match the trajectory or repeat a single frame"
            )
        return cls(streams, length, steps)

    def frame(self, index):
        i = 0 if self.length == 1 else index
        return {
            name: {
                "values": rows[i],
                "mask": mask[i] if mask is not None else None,
                "action_type": kind,
            }
            for name, (rows, mask, kind) in self.groups.items()
            if i < len(rows)
        }


def compatible_moves(moves, first_env):
    """A Runtime control frame supports one type per native group across all envs."""
    admitted, types, robot = {}, {}, None
    for env in sorted(moves, key=lambda env: (env < first_env, env)):
        move = moves[env]
        target = next(iter(move["groups"]), "").rpartition("/")[0]
        if robot is not None and target != robot:
            continue
        frame_types = {
            ("joint" if name.endswith("_ee") else name): ("qpos" if name.endswith("_ee") else group["action_type"])
            for name, group in move["groups"].items()
        }
        if any(name in types and types[name] != kind for name, kind in frame_types.items()):
            continue
        types.update(frame_types)
        admitted[env] = move
        robot = target
    return admitted
