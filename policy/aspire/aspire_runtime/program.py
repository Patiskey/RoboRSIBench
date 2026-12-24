"""Disposable block programs and public evidence. Never persist the runtime namespace."""

import ast
import contextlib
import hashlib
import io
import json
import math
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from functools import cache

import numpy as np
from cap_harness.errors import ApiError, ErrorCode
from cap_harness.runtime import (
    _SAFE_BUILTINS,
    _SAFE_CONSTRUCTORS,
    ProgramExecutionResult,
    ProgramExecutor,
    _ProgramValidator,
    _public_value,
)
from PIL import Image

from .embodiment import MAP_KEY

HEADER = 'import math\nreport = {"stage": "start"}\n'
FOOTER = "\nresult = report\n"


def public(value, depth=0):
    if depth > 7:
        return "..."
    if isinstance(value, np.ndarray):
        if value.size > 64:
            return {"shape": list(value.shape), "dtype": str(value.dtype)}
        return public(value.tolist(), depth + 1)
    if isinstance(value, np.generic):
        return public(value.item(), depth + 1)
    if is_dataclass(value) and not isinstance(value, type):
        value = {f.name: getattr(value, f.name) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): public(v, depth + 1) for k, v in list(value.items())[:100]}
    if isinstance(value, (list, tuple)):
        return [public(v, depth + 1) for v in value[:100]]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value[:4096]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:256]


def encode(value):
    return json.dumps(public(value), ensure_ascii=False, allow_nan=False)


def parse(text):
    clean = re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$", "", text.strip())
    reply = json.loads(clean)
    if not isinstance(reply, dict):
        raise TypeError("Expected one JSON object")
    return reply


class Program:
    def __init__(self):
        self.blocks = []

    @property
    def source(self):
        return HEADER + "\n".join(self.blocks) + FOOTER

    @property
    def digest(self):
        return hashlib.sha256(self.source.encode()).hexdigest()

    def change(self, reply, exam):
        action = reply.get("action")
        if action == "repeat" and self.blocks and not exam:
            return self.source
        code = reply.get("code", "").strip()
        if action == "append":
            number = len(self.blocks) + 1
        elif action == "revise" and not exam:
            number = reply["block"]
            if type(number) != int or not 1 <= number <= len(self.blocks):
                raise ValueError("Invalid block number")
        else:
            raise ValueError(
                "Expected append, Playground revise/repeat, done or give_up"
            )
        if (
            not re.match(rf"^# Code block {number}: [^\n]+\n", code)
            or len(re.findall("^# Code block ", code, re.MULTILINE)) != 1
        ):
            raise ValueError(
                f"Return exactly one # Code block {number}: description followed by code"
            )
        _ProgramValidator().visit(ast.parse(code))
        compile(code, "<generated-program>", "exec")
        self.blocks[number - 1 : number] = [code]
        return self.source if not exam or number == 1 else code + FOOTER


class Limit(BaseException):
    pass


@cache
def _initialize_array_methods():
    # Resolve lazy imports before generated programs enter the math-only runtime.
    sample = np.array([0.0, 1.0])
    for name in ("sum", "prod", "min", "max", "mean", "std", "var", "all", "any"):
        getattr(sample, name)()
    sample.clip(0, 1)
    # Printing an array inside a container uses repr, while print(array) uses str.
    repr(sample)
    str(sample)


class Executor(ProgramExecutor):
    """Use the full executor in Playground. Keep only the current exam's execution globals."""

    def __init__(self, registry):
        _initialize_array_methods()
        super().__init__(registry)
        self.namespace = {
            "__builtins__": _SAFE_BUILTINS,
            **_SAFE_CONSTRUCTORS,
            **self.public_namespace(),
        }

    def incremental(self, code):
        self._calls = []
        output = io.StringIO()
        try:
            tree = ast.parse(code, mode="exec")
            _ProgramValidator().visit(tree)
            compiled = compile(tree, "<generated-program>", "exec")
            with contextlib.redirect_stdout(output):
                exec(compiled, self.namespace, self.namespace)  # noqa: S102 - upstream AST and restricted globals
            value = _public_value(self.namespace.get("result"))
            return ProgramExecutionResult(
                True, value, output.getvalue(), tuple(self._calls)
            )
        except Exception as exc:  # noqa: BLE001 - match ProgramExecutor failure contract
            return ProgramExecutionResult(
                False,
                None,
                output.getvalue(),
                tuple(self._calls),
                ApiError(
                    ErrorCode.EXECUTION_FAILED,
                    f"program execution failed: {type(exc).__name__}: {exc}",
                    details={"exception_type": type(exc).__name__},
                ),
            )

    def run(self, code, exam, seconds):
        executed = set()
        deadline = time.monotonic() + seconds

        def line(frame, event, arg):
            if event == "line":
                executed.add(frame.f_lineno)
                if time.monotonic() >= deadline:
                    raise Limit
            return line

        def trace(frame, event, arg):
            if frame.f_code.co_filename == "<generated-program>":
                return line
            return None

        previous = sys.gettrace()
        try:
            sys.settrace(trace)
            result = self.incremental(code) if exam else self.execute_program(code)
        except Limit:
            result = self._failure(ErrorCode.TIMEOUT, "Program time budget exhausted")
        finally:
            sys.settrace(previous)
        return result, sorted(executed)


def snapshot(adapter):
    keys = adapter.core + adapter.rgb_keys
    if adapter.desc.get("other_robots"):
        keys.append("view/description")
    if adapter.navigation_available:
        keys.append(MAP_KEY)
    frame = adapter.read(keys)
    images = []
    for key in adapter.rgb_keys:
        stream = io.BytesIO()
        image = Image.fromarray(frame[key][0, ..., :3])
        image.thumbnail((768, 768))
        image.save(stream, format="PNG")
        images.append(stream.getvalue())
    summary = {k: v for k, v in frame.items() if k not in adapter.rgb_keys and k != MAP_KEY}
    if adapter.navigation_available:
        images.append(frame[MAP_KEY]["image_png"])
        # The model sees the annotated PNG. Programs get the unpainted grid from obs.read.
        reading = adapter.map_reading(frame)
        reading.pop("cells")
        summary[MAP_KEY] = {**reading, "image_number": len(images)}
    summary["camera_order"] = [k.split("/")[1] for k in adapter.rgb_keys]
    summary["camera_channels"] = adapter.channels
    return public(summary), images
