"""One blocking program thread, one host SDK and event loop."""

import asyncio
import json
import time

import requests
from cap_harness.providers.graspnet.client import ContactGraspNetProvider
from cap_harness.providers.http import _TRANSIENT_STATUS_CODES
from cap_harness.providers.sam3.client import Sam3Provider

from . import ROOT


class Bridge:
    def __init__(self, api, deadline=float("inf")):
        self.api = api
        self.loop = asyncio.get_running_loop()
        self.deadline = deadline
        self.terminal = None

    def call(self, coroutine):
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()
        except Exception as exc:
            reply = getattr(exc, "reply", {})
            if self.terminal is None and reply.get("code") in {
                "STEP_LIMIT",
                "WALL_LIMIT",
                "SCENE_CLOSED",
                "SCENE_READ_ONLY",
                "SUBMISSION_PENDING",
                "REVIEW_EXPIRED",
                "AUTO_RESET",
            }:
                self.terminal = reply
            raise

    @property
    def seconds(self):
        return self.deadline - time.monotonic()


class MeteredSession(requests.Session):
    """Keep upstream encoding, decoding, timeout handling and transient retry policy."""

    def __init__(self, bridge, name):
        super().__init__()
        self.trust_env = False  # loopback only
        self.bridge, self.name = bridge, name
        self.logical = None
        self.failures = 0

    def request(self, method, url, **kwargs):
        if method == "GET":
            return super().request(method, url, **kwargs)
        return self.bridge.call(self._send_metered(method, url, kwargs))

    async def _send_metered(self, method, url, kwargs):
        if self.logical is None:
            self.logical = self.bridge.api.model.request(role="vision", model=self.name)
        retryable = False
        try:
            async with self.logical.attempt():
                kwargs["allow_redirects"] = False
                kwargs["timeout"] = min(
                    kwargs["timeout"], max(0.1, self.bridge.seconds)
                )
                try:
                    response = await asyncio.to_thread(
                        super().request, method, url, **kwargs
                    )
                except (requests.ConnectionError, requests.Timeout):
                    retryable = True
                    raise
                retryable = response.status_code in _TRANSIENT_STATUS_CODES
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(response=response)
                try:
                    if not isinstance(response.json(), dict):
                        raise TypeError
                except (ValueError, TypeError):
                    raise requests.HTTPError(response=response)
                return response
        except requests.HTTPError as exc:
            # Return the original response so HttpProviderClient constructs the official error.
            return exc.response
        finally:
            self.failures += 1
            if not retryable or self.failures > 2:
                self.logical = None
                self.failures = 0


def providers(bridge):
    ports = json.loads((ROOT / "ports.json").read_text())

    def client(cls, name):
        port = ports[name]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"Invalid port for {name}")
        return cls(
            f"http://127.0.0.1:{port}",
            session=MeteredSession(bridge, name),
            max_retries=2,
        )

    return client(Sam3Provider, "sam3"), client(
        ContactGraspNetProvider, "contact_graspnet"
    )
