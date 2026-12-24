"""Resolve an entrypoint in the trusted source tree or its frozen copy."""

from pathlib import Path


def policy_entrypoint(directory: Path) -> Path:
    # Keep the selected entrypoint stable for existing policies with a policy.py helper.
    for name in ("agent.py", "policy.py"):
        source = directory / name
        if source.is_file() and not source.is_symlink():
            return source
    raise ValueError(f"Policy entry point not found: expected agent.py or policy.py in {directory}")
