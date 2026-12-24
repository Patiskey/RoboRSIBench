"""A minimal Codex policy loaded from this directory by the exam runner."""

import json

from plugin.RoboRSIBench.policy.base_policy import BasePolicy, ToolError


class SimplePolicy(BasePolicy):
    """Read public observations and ask one Codex session for the next action."""

    async def _end(self, status, *, frozen=False, reason=None):
        settle = self.api.done if status == "done" else self.api.give_up
        if self.api.phase == "exam":
            return await settle(reason=reason)
        if frozen:
            return await self.submit(status, reason=reason)
        attempt = (await settle(include_settled_attempt=True)).result
        return await self.submit(status, generation=attempt["generation"], reason=reason)

    async def interact(self):
        api = self.api
        handle = (await api.model.open(agent="codex", role="policy", sandbox="read-only")).result
        keys = ["exam/instruction", "exam/phase", "exam/step_budget", "exam/tools", "exam/prompts"]
        views = {"view/description", f"robot/{api.robot_name}/qpos", "view/arms", "view/chassis"}
        keys.extend(key for key in api.policy_available_keys if key in views or
                    (key.startswith("sensor/") and key.endswith(("/rgb", "/result"))))

        previous, failures, review_ref = None, 0, None
        while True:
            response = await api.read(keys, encoded=True, ref=review_ref)
            packet, images = response.result, response.attachments
            state = {k: item.get("value", item) for k, item in packet["items"].items()}
            messages = state["exam/prompts"]
            if messages["task_includes_instruction"]:
                state.pop("exam/instruction", None)
            state["exam/prompts"] = {key: messages[key] for key in ("system", "task")}
            frozen = review_ref is not None or state["exam/step_budget"]["remaining"] <= 0
            prompt = (
                'Return one JSON object. Declare {"status":"done"} only when public evidence '
                'verifies the goal, or {"status":"give_up"} if you cannot complete it. '
            )
            if frozen:
                prompt += "Review this frozen frame. Only a declaration is allowed."
            else:
                prompt += (
                    'To move, return {"action":{"qpos":[...],"steps":1}} or '
                    '{"action":{"groups":{...}}}. Stay within the remaining step budget.'
                )
            try:
                turn = (await api.model.coding(
                    handle=handle, images=images, stop_on_finalizing=not frozen,
                    prompt=prompt + "\n" + json.dumps({"observation": state, "previous": previous}, ensure_ascii=False),
                )).result
                if turn.get("returncode") != 0 or turn.get("timed_out"):
                    raise RuntimeError("Codex failed to produce a decision")
                decision = json.loads(turn["output"])
                if not isinstance(decision, dict) or len(decision) != 1:
                    raise ValueError("Expected one action or status")
                if decision.get("status") in ("done", "give_up"):
                    break
                args = decision.get("action")
                if frozen or not isinstance(args, dict) or set(args) - {"qpos", "groups", "valid_mask", "steps"}:
                    raise ValueError("Invalid action or status")
                receipt = (await api.action(**args)).result
                previous = {"executed_steps": receipt["executed_steps"], "budget_after": receipt["budget_after"]}
                failures = 0
                continue
            except ToolError as exc:
                code = exc.reply["code"]
                if code in ("STEP_LIMIT", "WALL_LIMIT"):
                    if code == "WALL_LIMIT" and api.phase == "exam":
                        return
                    if api.phase == "playground" or not exc.reply.get("observation_ref"):
                        return await self._end("give_up", frozen=True, reason="Budget exhausted")
                    review_ref = exc.reply["observation_ref"]
                    previous = {"code": code, "executed_steps": exc.reply.get("executed_steps")}
                    continue
                if code not in {"INVALID_REQUEST", "ACTION_REJECTED", "PLAN_FAILED"}:
                    raise
                previous = {"code": code, "error": str(exc)}
            except (TypeError, ValueError) as exc:
                previous = {"error": str(exc)}
            failures += 1
            if frozen or failures >= 3:
                return await self._end("give_up", frozen=frozen, reason="Invalid model decision")
        return await self._end(decision["status"], frozen=frozen)


Policy = SimplePolicy
