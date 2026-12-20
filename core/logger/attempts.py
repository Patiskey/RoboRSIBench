"""Policy-owned provider requests. A retry is a distinct attempt within a role."""

from decimal import Decimal

from .usage import COUNTERS, summarize


class PolicyAttempts:
    def __init__(self):
        self.records = {}

    def record(self, tool, args, *, seed, generation, running):
        identity = {}
        for field in ("request_id", "role", "model"):
            value = args.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(
                    f"Expected a nonempty {field} of at most 256 characters"
                )
            identity[field] = value
        attempt = args.get("attempt")
        if type(attempt) is not int or attempt < 1:
            raise ValueError("Expected a positive attempt number")
        key = (identity["role"], identity["request_id"], attempt)
        previous = self.records.get(key)
        if previous and identity["model"] != previous["model"]:
            raise ValueError("Attempt already registered for another model")
        if previous is None and not running:
            raise ValueError("Model scope is closed")
        row = previous or dict(
            **identity,
            attempt=attempt,
            seed=seed,
            generation=generation,
            coverage="policy_reported",
            status="pending",
            usage={},
            usage_complete=False,
        )
        if tool == "model.report":
            status = args.get("status")
            if status not in ("completed", "failed", "cancelled"):
                raise ValueError("Expected completed, failed or cancelled")
            raw = args.get("usage", {})
            if not isinstance(raw, dict) or raw.keys() - set(COUNTERS):
                raise ValueError("Expected canonical token counters")
            usage = {name: raw.get(name) for name in COUNTERS}
            if any(
                v is not None and (type(v) is not int or v < 0) for v in usage.values()
            ):
                raise ValueError("Token counts must be nonnegative integers or null")
            provider = args.get("provider_request_id")
            if provider is not None and (
                not isinstance(provider, str) or len(provider) > 256
            ):
                raise ValueError("Invalid provider request ID")
            final = dict(
                row,
                status=status,
                usage=usage,
                provider_request_id=provider,
                usage_complete=all(usage[k] is not None for k in COUNTERS[:2]),
            )
            if row["status"] != "pending" and row != final:
                raise ValueError("Conflicting final report for the same attempt")
            row = final
        self.records[key] = row
        return row, row != previous


def combined_summary(summaries, coverage):
    result = summarize([], coverage=coverage)
    for key in (
        "requests",
        "unknown_usage_requests",
        *("known_" + k for k in COUNTERS),
    ):
        result[key] = sum(s[key] for s in summaries)
    for key in COUNTERS:
        values = [s[key] for s in summaries]
        result[key] = sum(values) if all(v is not None for v in values) else None
    result["usage_complete"] = not result["unknown_usage_requests"]
    result["estimated_cost_complete"] = all(
        s["estimated_cost_complete"] for s in summaries
    )
    result["known_estimated_cost_usd"] = str(
        sum((Decimal(s["known_estimated_cost_usd"]) for s in summaries), Decimal(0))
    )
    return result


def campaign_usage(proxy_records, nodes):
    lanes = [lane for node in nodes.values() for lane in node.get("rows", [])]
    policy = summarize(
        [
            attempt
            for lane in lanes
            for attempt in lane.get("policy_model_attempts", [])
        ],
        coverage="policy_reported",
    )
    gateway = (
        summarize(proxy_records, coverage="proxy_only")
        if proxy_records is not None
        else combined_summary(
            [scope for lane in lanes for scope in lane.get("model_usage", [])],
            "gateway_scopes",
        )
    )
    combined = combined_summary([gateway, policy], "gateway_and_policy_reported")
    combined["by_source"] = {"gateway": gateway, "policy": policy}
    return combined
