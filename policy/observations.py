"""Helpers for policies that assemble selected raw fields into robot views."""

from ..core.interface.observation import assemble_observation, rollout_fields, rollout_selection, task_readings
from .base_policy import BasePolicy, ToolError


class ObservationPolicy(BasePolicy):
    observation_spec = None
    rollout_observation = None

    def default_rollout_request(self):
        """Return default per-rollout field selection for selective delivery."""
        cfg_rollout = self.policy_config.get("rollout_observation")
        grant = rollout_fields(self.api)
        cameras = {name: spec for name, spec in grant.get("cameras", {}).items() if spec.get("rgb")}
        head = next((name for name, spec in cameras.items() if spec.get("role") == "head"), next(iter(cameras), None))
        preferred = self.observation_spec or {}
        defaults = {
            "fields": [field for field in grant.get("fields", [])
                       if field in preferred.get("fields", ("description", "qpos", "arms", "chassis", "kinematics"))],
            "cameras": {head: ["rgb"]} if head else {},
            "include": ["step_budget", "images"],
        }
        return {**defaults, **(cfg_rollout or self.rollout_observation or {})}

    def task_observation_keys(self):
        """Discover the current task's authorized data beyond robot and camera views."""
        available = getattr(self.api, "policy_available_keys", ())
        if not isinstance(available, (list, tuple, set, frozenset)):
            return []
        cameras = rollout_fields(self.api).get("cameras", {})
        return task_readings(available, cameras)

    async def _read_frame(
        self,
        *,
        fields=None,
        cameras=None,
        include=None,
        task_keys=None,
        ref=None,
        capture_ref=False,
    ):
        """Selectively request observations within this policy's granted permissions."""
        options = {} if task_keys is None else {"task_keys": task_keys}
        selection, keys = self.observation_keys(fields=fields, cameras=cameras, include=include, **options)
        response = await self.api.read(keys, ref=ref, capture_ref=capture_ref, encoded=True)
        packet, blobs = response.result, response.attachments
        return assemble_observation(selection, packet, blobs)

    def observation_keys(self, *, fields=None, cameras=None, include=None, task_keys=None):
        options = {k: v for k, v in {"fields": fields, "cameras": cameras, "include": include}.items()
                   if v is not None}
        try:
            selection, keys = rollout_selection(options or self.default_rollout_request(), rollout_fields(self.api),
                                                robot=self.api.robot_name, playground=self.api.phase == "playground")
        except ValueError as exc:
            raise ToolError({"code": "PERMISSION_DENIED", "error": str(exc)}) from exc
        if task_keys is not None:
            requested = [task_keys] if isinstance(task_keys, str) else task_keys
            if not isinstance(requested, (list, tuple)) or any(not isinstance(key, str) for key in requested):
                raise ToolError({"code": "INVALID_REQUEST", "error": "Expected task observation paths"})
            allowed = set(self.task_observation_keys())
            for key in requested:
                if key not in allowed:
                    raise ToolError({"code": "PERMISSION_DENIED", "error": f"Task observation is not authorized: {key}"})
            selection["task_keys"] = list(dict.fromkeys(requested))
            keys.extend(selection["task_keys"])
        return selection, keys
