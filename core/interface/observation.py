"""Shared observation selection and the RoboRSIBench wire format."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import Any

PUBLIC_FIELDS = (
    "description",
    "qpos",
    "target_qpos",
    "qvel",
    "arms",
    "chassis",
    "kinematics",
)
PUBLIC_FIELD_SET = frozenset(PUBLIC_FIELDS)

CAMERA_CHANNELS = ("rgb", "depth", "calibration")
CAMERA_CHANNEL_SET = frozenset(CAMERA_CHANNELS)

CALIBRATION_KEYS = (
    "intrinsics",
    "optical_position_env",
    "optical_rotation_env",
    "pos_w",
    "quat_w_world",
)

OBSERVATION_FIELD_KEYS: dict[str, tuple[str, ...]] = {
    "description": (
        "joint_names",
        "control_dt_s",
        "robot_name",
        "embodiment",
        "control_groups",
        "arm_frames",
        "joint_position_units",
        "action_groups",
        "action_types",
        "velocity_limits",
        "other_robots",
    ),
    "qpos": ("qpos",),
    "target_qpos": ("target_qpos",),
    "qvel": ("qvel",),
    "arms": ("robot", "pose_format"),
    "chassis": ("chassis",),
    "kinematics": ("kinematics_available", "models"),
}

INCLUDE_KEYS = frozenset({"images", "step_budget"})
OBSERVE_ARG_KEYS = frozenset({"include", "fields", "cameras", "ref", "capture_ref"})
_NAME_RE = re.compile(r"[\w.-]+")


def _validate_camera_name(name: Any) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid camera name: {name!r}")
    return name


def _normalize_fields(fields: Any) -> list[str]:
    if not isinstance(fields, (list, tuple)):
        raise ValueError("Observation 'fields' must be a list of field names")
    ordered: list[str] = []
    seen: set[str] = set()
    for item in fields:
        if not isinstance(item, str) or item not in PUBLIC_FIELD_SET:
            raise ValueError(f"Unknown public robot field: {item!r}")
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def normalize_camera_spec(
    name: Any,
    spec: Any,
    *,
    require_role: bool = False,
    allow_channel_list: bool = True,
) -> dict[str, Any]:
    """Validate and canonicalize one camera channel specification."""
    _validate_camera_name(name)
    if isinstance(spec, (list, tuple)):
        if require_role or not allow_channel_list:
            raise ValueError(f"Camera {name!r} expects a mapping with role and channels")
        channels: set[str] = set()
        for ch in spec:
            if not isinstance(ch, str) or ch not in CAMERA_CHANNEL_SET:
                raise ValueError(f"Unknown camera channel for {name!r}: {ch!r}")
            channels.add(ch)
        return {ch: (ch in channels) for ch in CAMERA_CHANNELS}
    if not isinstance(spec, dict):
        raise ValueError(f"Invalid camera configuration: {name!r}")
    extra = set(spec) - {"role", *CAMERA_CHANNELS}
    if extra:
        raise ValueError(f"Invalid camera configuration keys for {name!r}: {sorted(extra)}")
    role = spec.get("role")
    if require_role:
        if not isinstance(role, str) or not role:
            raise ValueError(f"Each public camera needs a name and role: {name!r}")
    elif role is not None and (not isinstance(role, str) or not role):
        raise ValueError(f"Invalid camera role for {name!r}: {role!r}")
    for key, value in spec.items():
        if key != "role" and type(value) is not bool:
            raise ValueError(f"Camera channel {name}.{key} must be a boolean")
    entry: dict[str, Any] = {ch: bool(spec.get(ch, False)) for ch in CAMERA_CHANNELS}
    if role is not None:
        entry["role"] = role
    return entry


def normalize_observation_spec(
    raw: Any,
    *,
    require_role: bool = False,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Validate and canonicalize an observation spec (`fields` and/or `cameras`)."""
    if not isinstance(raw, dict):
        raise ValueError("Observation spec must be a mapping")
    extra = set(raw) - {"fields", "cameras"}
    if extra:
        raise ValueError(f"Unknown observation spec keys: {sorted(extra)}")
    result: dict[str, Any] = {}
    if "fields" in raw and raw["fields"] is not None:
        result["fields"] = _normalize_fields(raw["fields"])
    elif not allow_partial:
        raise ValueError("Observation spec requires 'fields'")

    if "cameras" in raw and raw["cameras"] is not None:
        raw_cams = raw["cameras"]
        if isinstance(raw_cams, dict):
            result["cameras"] = {
                _validate_camera_name(cam_name): normalize_camera_spec(
                    cam_name,
                    cam_spec,
                    require_role=require_role,
                    allow_channel_list=not require_role,
                )
                for cam_name, cam_spec in raw_cams.items()
            }
        elif isinstance(raw_cams, (list, tuple)) and allow_partial and not require_role:
            result["cameras"] = {
                _validate_camera_name(cam_name): None for cam_name in raw_cams
            }
        else:
            raise ValueError("Observation 'cameras' must be a camera mapping")
    elif not allow_partial:
        raise ValueError("Observation spec requires 'cameras'")
    return result


CALIBRATION_FIELDS = frozenset({"intrinsic_matrices", "pos_w", "quat_w_world"})


def _entity_rules(raw, group):
    if not isinstance(raw, dict):
        raise ValueError(f"policy.observation.{group} must map names to key lists")
    rules = {}
    for pattern, keys in raw.items():
        if not isinstance(pattern, str) or not re.fullmatch(r"[\w.*?-]+", pattern):
            raise ValueError(f"Invalid {group} name pattern: {pattern!r}")
        if not isinstance(keys, list) or any(
            not isinstance(key, str) or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", key)
            for key in keys
        ):
            raise ValueError(f"Expected exact keys for {group} pattern {pattern!r}")
        rules[pattern] = list(dict.fromkeys(keys))
    return rules


def observation_limit(raw):
    """Validate field permissions. Only task-declared entities can match."""
    if not isinstance(raw, dict) or set(raw) - {"fields", "sensors", "actors"}:
        raise ValueError("policy.observation accepts fields, sensors and actors")
    result = {"sensors": _entity_rules(raw.get("sensors", {}), "sensors")}
    if "actors" in raw:
        result["actors"] = _entity_rules(raw["actors"], "actors")
    if "fields" in raw:
        result["fields"] = _normalize_fields(raw["fields"])
    return result


def policy_permissions(config):
    if "allowed_observation" in config:
        raise ValueError("Move sensor permissions to policy.observation.sensors")
    return (config.get("policy") or {}).get("observation", {})


def requested_keys(rules, name):
    """An exact override (including []) wins. Otherwise combine matching globs."""
    if name in rules:
        return set(rules[name])
    return {key for pattern, keys in rules.items() if fnmatchcase(name, pattern) for key in keys}


def restrict_access(access, permissions):
    """Project a task's grant once for prompts, discovery, images and direct reads."""
    limit = observation_limit(permissions)
    public = access["public"]
    fields = [f for f in public["fields"] if f in limit.get("fields", PUBLIC_FIELDS)]
    rules = limit["sensors"]
    names = set(public["cameras"])
    names.update(k.split("/", 2)[1] for k in access["keys"] if k.startswith("sensor/"))
    allowed = {}
    for name in names:
        keys = requested_keys(rules, name)
        if "calibration" in keys and name in public["cameras"]:
            keys.update(CALIBRATION_FIELDS)
        allowed[name] = keys

    cameras = {}
    for name, profile in public["cameras"].items():
        keys = allowed[name]
        channels = {ch: True for ch in ("rgb", "depth") if profile.get(ch) and ch in keys}
        if profile.get("calibration") and CALIBRATION_FIELDS <= keys:
            channels["calibration"] = True
        if channels:
            cameras[name] = {"role": profile["role"], **channels}

    def permitted(path):
        kind, name, *rest = path.split("/", 2)
        if kind == "actor":
            return bool(rest) and rest[0] in requested_keys(limit.get("actors", {}), name)
        if kind == "sensor":
            return bool(rest) and rest[0] in allowed[name]
        if kind == "view":
            if name == "camera":
                return cameras.get(rest[0], {}).get("calibration", False)
            return name in fields
        if kind == "robot":
            field = rest[0].partition("/")[0]
            if field == "embodiment":
                return "description" in fields and (name == public["robot"] or "qpos" in fields)
            if field == "link":
                return "arms" in fields and rest[0].endswith("/pose")
            if field == "chassis":
                return "chassis" in fields and rest[0] == "chassis/pose"
            return rest[0] in {"qpos", "target_qpos", "qvel"} and field in fields
        return False

    return {"keys": [key for key in access["keys"] if permitted(key)],
            "public": {**public, "fields": fields, "cameras": cameras}}


def observation_spec_from_keys(keys, robot):
    """Group published paths for adapters that select fields or camera channels."""
    keys = set(keys)
    fields = [name for name in PUBLIC_FIELDS
              if f"view/{name}" in keys or f"robot/{robot}/{name}" in keys]
    roles = {"head_camera": "head", "left_camera": "left_wrist", "right_camera": "right_wrist"}
    cameras = {}
    for path in sorted(keys):
        parts = path.split("/")
        if len(parts) != 3:
            continue
        group, name, channel = parts
        if group == "view" and name == "camera":
            name, channel = channel, "calibration"
        elif group != "sensor" or channel not in ("rgb", "depth"):
            continue
        cameras.setdefault(name, {"role": roles.get(name, name)})[channel] = True
    return {"fields": fields, "cameras": cameras}


def rollout_fields(api):
    """Project the current key list on demand, including after a reset."""
    return observation_spec_from_keys(api.policy_available_keys, api.robot_name)


def observation_spec_from_public(public: dict[str, Any]) -> dict[str, Any]:
    """Extract a canonical observation spec from an environment `public` block."""
    if not isinstance(public, dict):
        raise ValueError("Environment public configuration must be a mapping")
    cameras = public.get("cameras") or {}
    return normalize_observation_spec(
        {"fields": public.get("fields", []), "cameras": cameras},
        require_role=True,
        allow_partial=False,
    )


def public_from_observation_spec(robot: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Convert a canonical observation spec into the compact `public` dict for ExamTools."""
    cameras: dict[str, dict[str, Any]] = {}
    for name, cam in spec["cameras"].items():
        entry: dict[str, Any] = {}
        if "role" in cam:
            entry["role"] = cam["role"]
        for ch in CAMERA_CHANNELS:
            if cam.get(ch):
                entry[ch] = True
        cameras[name] = entry
    return {
        "robot": robot,
        "fields": list(spec["fields"]),
        "cameras": cameras,
    }


def compact_observation_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Serialize a canonical observation spec cleanly for logs and wire replies."""
    cameras: dict[str, dict[str, Any]] = {}
    for name, cam in spec["cameras"].items():
        entry: dict[str, Any] = {}
        if "role" in cam:
            entry["role"] = cam["role"]
        for ch in CAMERA_CHANNELS:
            entry[ch] = bool(cam.get(ch, False))
        cameras[name] = entry
    return {
        "fields": list(spec["fields"]),
        "cameras": cameras,
    }


def validate_observation_subset(
    requested: dict[str, Any],
    ceiling: dict[str, Any],
    *,
    context: str = "Observation request",
) -> dict[str, Any]:
    """Fail-closed validation ensuring `requested` is a strict subset of `ceiling`."""
    ceil_fields = list(ceiling["fields"])
    ceil_field_set = set(ceil_fields)
    ceil_cams = ceiling["cameras"]

    req = normalize_observation_spec(requested, require_role=False, allow_partial=True)
    if "fields" not in req:
        resolved_fields = list(ceil_fields)
    else:
        disallowed = [f for f in req["fields"] if f not in ceil_field_set]
        if disallowed:
            raise ValueError(f"{context} exceeds allowed fields: {disallowed}")
        resolved_fields = list(req["fields"])

    if "cameras" not in req:
        resolved_cameras = {name: dict(cam) for name, cam in ceil_cams.items()}
    else:
        resolved_cameras = {}
        for cam_name, cam_req in req["cameras"].items():
            if cam_name not in ceil_cams:
                raise ValueError(f"{context} exceeds allowed cameras: [{cam_name!r}]")
            ceil_cam = ceil_cams[cam_name]
            if cam_req is None:
                resolved_cameras[cam_name] = dict(ceil_cam)
                continue
            if (
                "role" in cam_req
                and "role" in ceil_cam
                and cam_req["role"] != ceil_cam["role"]
            ):
                raise ValueError(
                    f"{context} camera role mismatch for {cam_name!r}: "
                    f"requested {cam_req['role']!r}, allowed {ceil_cam['role']!r}"
                )
            for ch in CAMERA_CHANNELS:
                if cam_req.get(ch) and not ceil_cam.get(ch):
                    raise ValueError(
                        f"{context} exceeds allowed camera channel: {cam_name}.{ch}"
                    )
            entry = {ch: bool(cam_req.get(ch, False)) for ch in CAMERA_CHANNELS}
            if "role" in ceil_cam:
                entry["role"] = ceil_cam["role"]
            resolved_cameras[cam_name] = entry

    return {"fields": resolved_fields, "cameras": resolved_cameras}


def has_binary_camera_channels(spec: dict[str, Any]) -> bool:
    """Return True if any camera in `spec` enables a binary payload channel (rgb or depth)."""
    return any(
        bool(cam.get("rgb") or cam.get("depth")) for cam in spec["cameras"].values()
    )


def resolve_rollout_request(
    args: Any,
    allowed_spec: dict[str, Any],
) -> tuple[dict[str, Any], bool, bool]:
    """Parse and fail-closed validate one `observe` RPC request against session permission."""
    if not isinstance(args, dict):
        raise ValueError("Expected observe argument object")
    extra = set(args) - OBSERVE_ARG_KEYS
    if extra:
        raise ValueError(f"Unsupported observe arguments: {sorted(extra)}")
    include = args.get("include", ["step_budget", "images"])
    if not isinstance(include, list) or any(k not in INCLUDE_KEYS for k in include):
        raise ValueError("Expected include list with images or step_budget")

    partial: dict[str, Any] = {}
    if "fields" in args and args["fields"] is not None:
        partial["fields"] = args["fields"]
    if "cameras" in args and args["cameras"] is not None:
        partial["cameras"] = args["cameras"]
    request_spec = validate_observation_subset(
        partial, allowed_spec, context="Rollout observe request"
    )
    include_images = "images" in include and has_binary_camera_channels(request_spec)
    include_step_budget = "step_budget" in include
    return request_spec, include_images, include_step_budget


def rollout_selection(args, allowed, *, robot, playground):
    """Resolve the optional convenience view into an explicit key list."""
    options = dict(args)
    if options.get("fields") is None:
        options["fields"] = []
    if options.get("cameras") is None:
        options["cameras"] = {}
    spec, images, budget = resolve_rollout_request(options, allowed)
    keys = ["exam/" + k for k in ("phase", "frame", "simulation_time_s", "instruction", "tools", "prompts")]
    if playground:
        keys.extend(("exam/seed", "exam/generation"))
    if budget:
        keys.append("exam/step_budget")
    for field in spec["fields"]:
        keys.append(f"robot/{robot}/{field}" if field in ("qpos", "qvel", "target_qpos")
                    else f"view/{field}")
    for cam, profile in spec["cameras"].items():
        if profile.get("calibration"):
            keys.append(f"view/camera/{cam}")
        if images:
            keys.extend(f"sensor/{cam}/{ch}" for ch in ("rgb", "depth") if profile.get(ch))
    return spec, keys


def assemble_observation(selection, packet, blobs):
    """Assemble selected read results for the high-level policy convenience API."""
    obs = {"camera_info": {cam: {k: v for k, v in profile.items() if v} for cam, profile in selection["cameras"].items()},
           "cameras": list(selection["cameras"]), "attachments": [], "kinematics_available": False}
    if "auto_reset" in packet:
        obs["auto_reset"] = packet["auto_reset"]
    task_keys = frozenset(selection.get("task_keys", ()))
    if "task_keys" in selection:
        obs["task_observations"] = {}
    images = []
    for key, item in packet["items"].items():
        if key in task_keys:
            obs["task_observations"][key] = item["value"]
        elif key.startswith("exam/"):
            obs[key[5:]] = item["value"]
        elif key.startswith("view/camera/"):
            obs["camera_info"][key[12:]].update(item["value"])
        elif key == "view/kinematics":
            obs["kinematics_available"] = item["value"]["kinematics_available"]
        elif key.startswith("view/"):
            obs.update(item["value"])
        elif key.startswith("sensor/"):
            _, camera, field = key.split("/")
            images.append(blobs[item["index"]])
            obs["attachments"].append({"camera": camera, "field": field,
                                       **{k: item[k] for k in ("shape", "format") if k in item}})
        else:
            obs[key.rsplit("/", 1)[1]] = item["value"]
    if "observation_ref" in packet:
        obs["observation_ref"] = packet["observation_ref"]
    return obs, images


def filter_observation(
    raw: dict[str, Any],
    media: list[bytes] | tuple[bytes, ...],
    spec: dict[str, Any],
    *,
    images: bool = True,
) -> tuple[dict[str, Any], list[bytes]]:
    """Defensively enforce `spec` over an observation dict and its binary media attachments."""
    public_keys = {"frame", "simulation_time_s", "instruction", "attachments", "cameras", "camera_info",
                   "phase", "seed", "step_budget", "tools", "prompts", "observation_ref"}
    if raw.get("phase") == "playground":
        public_keys.add("generation")
    public_keys.update(key for field in OBSERVATION_FIELD_KEYS.values() for key in field)
    filtered = {k: raw[k] for k in public_keys if k in raw}
    allowed_fields = set(spec["fields"])

    for field_name, keys in OBSERVATION_FIELD_KEYS.items():
        if field_name == "kinematics":
            if "kinematics" not in allowed_fields:
                filtered.pop("models", None)
                filtered["kinematics_available"] = False
            elif "kinematics_available" in filtered:
                filtered["kinematics_available"] = bool(filtered["kinematics_available"])
        elif field_name not in allowed_fields:
            for key in keys:
                filtered.pop(key, None)

    has_camera_schema = any(
        key in filtered for key in ("camera_info", "attachments", "cameras")
    )
    if has_camera_schema:
        raw_cam_info = (
            filtered.get("camera_info")
            if isinstance(filtered.get("camera_info"), dict)
            else {}
        )
        new_cam_info: dict[str, dict[str, Any]] = {}
        for cam_name, cam_spec in spec["cameras"].items():
            if cam_name not in raw_cam_info:
                continue
            src = raw_cam_info[cam_name]
            entry: dict[str, Any] = {}
            role = src.get("role", cam_spec.get("role"))
            if role is not None:
                entry["role"] = role
            for ch in CAMERA_CHANNELS:
                if cam_spec.get(ch):
                    entry[ch] = True
            if cam_spec.get("calibration"):
                for ck in CALIBRATION_KEYS:
                    if ck in src:
                        entry[ck] = src[ck]
            new_cam_info[cam_name] = entry

        if "camera_info" in filtered:
            filtered["camera_info"] = new_cam_info
        if "cameras" in filtered:
            filtered["cameras"] = list(new_cam_info)

        raw_attachments = filtered.get("attachments")
        if not images:
            if "attachments" in filtered:
                filtered["attachments"] = []
            new_media: list[bytes] = []
        elif isinstance(raw_attachments, list):
            new_attachments: list[dict[str, Any]] = []
            new_media = []
            for meta, payload in zip(raw_attachments, media):
                cam = meta.get("camera") if isinstance(meta, dict) else None
                ch = meta.get("field") if isinstance(meta, dict) else None
                if cam in spec["cameras"] and ch in ("rgb", "depth") and spec["cameras"][cam].get(ch):
                    new_attachments.append(meta)
                    new_media.append(payload)
            filtered["attachments"] = new_attachments
        else:
            new_media = []  # Media without camera/channel metadata cannot be authorized.
    else:
        new_media = []

    return filtered, new_media


def image_key(key):
    return key.startswith("sensor/") and key.endswith(("/rgb", "/raw_rgb", "/depth"))


def task_readings(available, cameras):
    """Granted task keys beyond the standard robot and camera projections."""
    channels = {
        f"sensor/{name}/{field}" for name, camera in cameras.items()
        for field in ("intrinsic_matrices", "pos_w", "quat_w_world") if camera.get("calibration")
    }
    return [
        key for key in available
        if not key.startswith(("exam/", "robot/", "view/"))
        and not image_key(key) and key not in channels
    ]


def native_read_request(path, robot):
    if not isinstance(path, str):
        raise ValueError("Expected a native observation path")
    parts = path.split("/")
    if len(parts) == 3 and parts[0] == "sensor":
        channel = {"intrinsic_matrices": "calibration", "pos_w": "calibration",
                   "quat_w_world": "calibration"}.get(parts[2], parts[2])
        if channel in CAMERA_CHANNELS and parts[2] != "calibration":
            include = ["images"] if channel in ("rgb", "depth") else []
            return {"fields": [], "cameras": {parts[1]: {channel: True}}, "include": include}
    if len(parts) == 3 and parts[0] == "robot" and parts[2] == "embodiment":
        return {"fields": ["description"], "cameras": {}, "include": []}
    if parts[:2] == ["robot", robot]:
        if len(parts) == 3 and parts[2] in ("qpos", "target_qpos", "qvel"):
            return {"fields": [parts[2]], "cameras": {}, "include": []}
        if parts[2:] == ["chassis", "pose"]:
            return {"fields": ["chassis"], "cameras": {}, "include": []}
        if len(parts) == 5 and parts[2] == "link" and parts[4] == "pose":
            return {"fields": ["description", "arms"], "cameras": {}, "include": []}
    raise ValueError("Observation path is not published for this session")


def native_read_result(path, observation, media):
    parts = path.split("/")
    value = None
    if parts[0] == "sensor":
        name, field = parts[1:]
        if field in ("rgb", "depth"):
            for meta, data in zip(observation.get("attachments", []), media, strict=True):
                if (meta["camera"], meta["field"]) == (name, field):
                    return {"format": meta["format"], "frame": observation["frame"]}, [data]
        else:
            field = "intrinsics" if field == "intrinsic_matrices" else field
            value = observation.get("camera_info", {}).get(name, {}).get(field)
    elif len(parts) == 3 and parts[2] == "embodiment":
        robot = observation.get("other_robots", {}).get(parts[1], observation)
        from roboevolve.observation.utils.values import encode_label

        row = encode_label(robot.get("embodiment") or "unknown", 1)[0]
        return {"value": row.tolist(), "dtype": "uint8", "frame": observation["frame"]}, []
    elif len(parts) == 3:
        value = observation.get(parts[2])
    elif parts[2] == "chassis":
        value = observation.get("chassis", {}).get("pose")
    else:
        for arm, frames in observation.get("arm_frames", {}).items():
            for link, key in (("ee_link", "pose"), ("base_link", "base_pose")):
                if frames.get(link) == parts[3]:
                    pose = observation.get("robot", {}).get(arm, {}).get(key)
                    if pose is not None:
                        value = [*pose[:3], *pose[4:], pose[3]]
    if value is None:
        raise ObservationFieldUnavailable("Observation path is absent from this frame")
    return {"value": value, "frame": observation["frame"]}, []


EXAM_KEYS = frozenset({"phase", "seed", "generation", "step_budget", "tools", "prompts",
                       "instruction", "frame", "simulation_time_s"})


class ObservationPermissionError(PermissionError):
    """All unauthorized paths in request order."""

    def __init__(self, denied_keys: list[str]):
        self.denied_keys = denied_keys
        super().__init__("Observation keys not authorized: " + ", ".join(denied_keys))


class ObservationFieldUnavailable(ValueError):
    """An authorized field has no value in this observation."""


class ObservationFrameExpired(ValueError):
    """The requested fields can no longer be retrieved from this frame."""


def available_read_keys(native, *, playground):
    """The server owns exam/ metadata, even if a task advertises a conflicting key."""
    metadata = EXAM_KEYS if playground else EXAM_KEYS - {"seed", "generation"}
    return frozenset(k for k in native if not k.startswith("exam/")) | {"exam/" + k for k in metadata}


def read_selection(keys, available_keys):
    """Authorize the complete request before any field is fetched."""
    if isinstance(keys, str):
        keys = [keys]
    if not isinstance(keys, list) or not keys or any(not isinstance(k, str) or not k for k in keys):
        raise ValueError("Expected a key or a nonempty list of observation keys")
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate observation key")
    denied = [path for path in keys if path not in available_keys]
    if denied:
        raise ObservationPermissionError(denied)
    return keys


def project_key(path, observation, media):
    """Read a field from a previously captured public projection."""
    if path.startswith("exam/"):
        key = path[5:]
        if key not in observation:
            raise ObservationFieldUnavailable(path)
        return {"value": observation[key]}, []
    if path.startswith("view/camera/"):
        camera = observation.get("camera_info", {}).get(path[12:])
        if camera is None:
            raise ObservationFieldUnavailable(path)
        return {"value": {k: camera[k] for k in CALIBRATION_KEYS if k in camera}}, []
    if path.startswith("view/"):
        field = path[5:]
        return {"value": {key: observation[key] for key in OBSERVATION_FIELD_KEYS[field]
                          if key in observation}}, []
    return native_read_result(path, observation, media)


def select_items(items, keys, read_blob):
    """Keep only the requested payloads, with binary indices local to this reply."""
    selected, blobs = {}, []
    for key in keys:
        entry = dict(items[key])
        if "index" in entry:
            blob = read_blob(entry["index"])
            entry["index"] = len(blobs)
            blobs.append(blob)
        selected[key] = entry
    return selected, blobs
