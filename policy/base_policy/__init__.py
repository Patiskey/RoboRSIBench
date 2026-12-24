"""Public policy lifecycle and runner."""

import asyncio
from abc import ABC, abstractmethod

from ...core.interface.wire import PolicyClient, RequestDisconnected, Response, ToolError


class InfrastructureError(RuntimeError):
    """A required platform input, runtime, or service is unavailable."""


class BasePolicy(ABC):
    """One policy instance per node. The policy controls the loop and submission."""

    def __init__(self, api: PolicyClient):
        self.api = api
        self.policy_config = dict(getattr(api, "policy_config", None) or {})

    async def handshake(self) -> tuple[str, ...]:
        """Initialize the API before interact(). The API owns the readable keys."""
        await self.api._ready.wait()
        if not hasattr(self.api, "policy_available_keys"):
            raise InfrastructureError("Disconnected during session startup")
        return self.api.policy_available_keys

    @abstractmethod
    async def interact(self):
        """Run this node, including any retries and final submission."""
        ...

    async def submit(
        self,
        status: str | None = None,
        *,
        generation: int | None = None,
        reason: str | None = None,
        declaration_source: str | None = None,
    ) -> Response:
        """Override to persist experience, then call super().submit() to finish this node."""
        return await self.api.finish(
            status=status, generation=generation, reason=reason,
            declaration_source=declaration_source,
        )

    async def read_kinematics(self, arm: str) -> dict:
        """Read the serial model for an arm from the authorized kinematics view."""
        return await read_kinematics(self.api, arm)


async def read_kinematics(api, arm):
    if not isinstance(arm, str) or not arm:
        raise ValueError("Expected a nonempty arm name")
    view = (await api.read("view/kinematics")).result
    model = view.get("models", {}).get(arm)
    if not model or "error" in model:
        raise ValueError((model or {}).get("error", f"No kinematics for arm {arm!r}"))
    return model


async def run_policy(
    policy_type, socket_path=None, *, connection=None, receipt_connection=None, policy_config=None
):
    if not issubclass(policy_type, BasePolicy):
        raise TypeError("A RoboRSIBench policy must inherit BasePolicy")
    reader, writer = await asyncio.open_unix_connection(socket_path, sock=connection)
    client = PolicyClient(reader, writer, policy_config=policy_config)
    try:
        if receipt_connection is not None:
            receipt_reader, receipt_writer = await asyncio.open_unix_connection(sock=receipt_connection)
            client.receipt_client = PolicyClient(receipt_reader, receipt_writer)
        policy = policy_type(client)
        await policy.handshake()
        await policy.interact()
    except RequestDisconnected as exc:
        raise InfrastructureError("Exam host disconnected") from exc
    finally:
        await client.close()
