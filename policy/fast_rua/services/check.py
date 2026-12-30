"""Preflight check for local Fast-RUA vLLM and SAM3 providers configured in ports.json."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

POLICY_DIR = Path(__file__).resolve().parents[1]


def check_vllm(port: int, model: str) -> None:
    base = f"http://127.0.0.1:{port}/v1"
    with httpx.Client(timeout=60.0, trust_env=False) as client:
        models = client.get(f"{base}/models")
        models.raise_for_status()
        for thinking in (False, True):
            body = {
                "model": model,
                "messages": [{"role": "user", "content": "Say ok."}],
                "max_tokens": 32,
                "temperature": 0.0,
                "stream": False,
                "chat_template_kwargs": {"enable_thinking": thinking},
            }
            resp = client.post(f"{base}/chat/completions", json=body)
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage") or {}
            if "prompt_tokens" not in usage or "completion_tokens" not in usage:
                raise RuntimeError(f"vLLM omitted token usage counters: {data}")
            print(f"vLLM enable_thinking={thinking}: OK usage={usage}")


def check_sam3(port: int) -> None:
    with httpx.Client(timeout=15.0, trust_env=False) as client:
        resp = client.get(f"http://127.0.0.1:{port}/health")
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"SAM3 health not ok: {data}")
        print(f"SAM3 /health: OK ({data})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="fast-rua-qwen27b")
    parser.add_argument("--ports", type=Path, default=POLICY_DIR / "ports.json")
    args = parser.parse_args(argv)

    ports = json.loads(args.ports.read_text(encoding="utf-8"))
    check_vllm(int(ports["vllm"]), args.model)
    if "sam3" in ports:
        check_sam3(int(ports["sam3"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
