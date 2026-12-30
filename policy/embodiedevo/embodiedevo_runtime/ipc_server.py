"""Atomic ``.roborsibench_ipc/`` file-exchange server replacing ``AF_UNIX`` sockets."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from .bridge import SyncBridge
from .executor import InProcessExecutor
from .observations import ObservationExporter
from .primitives import PrimitivesAdapter

IPC_DIR_NAME = ".roborsibench_ipc"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class FileIpcServer:
    """Async watcher serving ``scripts/env.py`` requests over ``.roborsibench_ipc/``."""

    def __init__(
        self,
        *,
        workspace: Path,
        adapter: PrimitivesAdapter,
        executor: InProcessExecutor,
        exporter: ObservationExporter,
        bridge: SyncBridge,
        exam: bool,
        execution_budget: int = 80,
        snippet_timeout_s: float = 120.0,
    ) -> None:
        self.workspace = workspace.resolve()
        self.ipc_dir = self.workspace / IPC_DIR_NAME
        self.ipc_dir.mkdir(parents=True, exist_ok=True)
        self.adapter = adapter
        self.executor = executor
        self.exporter = exporter
        self.bridge = bridge
        self.exam = bool(exam)
        self.execution_budget = int(execution_budget)
        self.snippet_timeout_s = float(snippet_timeout_s)

        self.executions_used = 0
        self.declared: dict[str, Any] | None = None
        self.finished = False
        self.review_only = False
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    def set_review_only(self, enabled: bool) -> None:
        self.review_only = bool(enabled)
        if enabled:
            self.finished = False

    def _budget_snapshot(self) -> dict[str, Any]:
        budget = (self.adapter.last_obs.get("step_budget") or {})
        return {
            "execution_budget": self.execution_budget,
            "executions_used": self.executions_used,
            "executions_remaining": max(0, self.execution_budget - self.executions_used),
            "native_action_limit": budget.get("limit"),
            "native_steps_used": self.adapter.native_steps_used,
            "native_steps_remaining": budget.get("remaining"),
            "finished": self.finished,
            "review_only": self.review_only,
        }

    async def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        op = str(req.get("op") or "").strip()
        if op == "status":
            if self.bridge.terminal is None:
                try:
                    cur_b = (await self.adapter.api.read("exam/step_budget")).result
                    self.adapter.last_obs["step_budget"] = dict(cur_b)
                except Exception:
                    pass
            return {"ok": True, "op": "status", **self._budget_snapshot()}

        if op == "finish":
            status = str(req.get("status") or "done").strip().lower()
            reason = str(req.get("reason") or "").strip()
            if status not in ("done", "give_up"):
                return {"ok": False, "error": f"Invalid finish status: {status!r}"}
            if self.exam and not reason:
                return {
                    "ok": False,
                    "error": "Exam finish requires a specific --reason citing visual/sensor evidence",
                }
            if not reason:
                reason = f"Declared {status} via scripts/env.py finish"
            if self.declared is None:
                self.declared = {"action": status, "reason": reason}
            self.finished = True
            return {
                "ok": True,
                "op": "finish",
                "status": status,
                "reason": reason,
                **self._budget_snapshot(),
            }

        if self.finished:
            return {"ok": False, "error": "Session has already finished.", **self._budget_snapshot()}
        if self.review_only:
            return {
                "ok": False,
                "error": "Session is in frozen review mode. Run `python3 scripts/env.py finish --status done|give_up --reason '...'` only.",
                **self._budget_snapshot(),
            }
        if self.bridge.terminal is not None:
            return {
                "ok": False,
                "error": f"Episode reached terminal state ({self.bridge.terminal.get('code')})",
                "terminal": self.bridge.terminal,
                **self._budget_snapshot(),
            }
        if self.executions_used >= self.execution_budget:
            return {
                "ok": False,
                "error": "Code-execution budget exhausted. Run `finish`.",
                **self._budget_snapshot(),
            }

        if op == "instruction":
            self.executions_used += 1
            return {
                "ok": True,
                "op": "instruction",
                "instruction": self.adapter.get_instruction(),
                **self._budget_snapshot(),
            }

        if op == "observe":
            self.executions_used += 1
            obs = await asyncio.to_thread(self.adapter.get_observation)
            exported = await asyncio.to_thread(
                self.exporter.export, obs, result_meta={"op": "observe", "ok": True}
            )
            return {"ok": True, "op": "observe", **exported, **self._budget_snapshot()}

        if op == "reset":
            if self.exam:
                return {"ok": False, "error": "reset is forbidden in Exam mode", **self._budget_snapshot()}
            self.executions_used += 1
            seed_mode = str(req.get("seed_mode") or "same")
            status = str(req.get("status") or "reset")
            reason = str(req.get("reason") or "")
            try:
                obs, info = await asyncio.to_thread(
                    self.adapter.reset, seed_mode=seed_mode, status=status, reason=reason
                )
            except Exception as exc:
                return {"ok": False, "op": "reset", "error": str(exc), **self._budget_snapshot()}
            exported = await asyncio.to_thread(
                self.exporter.export, obs, result_meta={"op": "reset", "ok": True, "info": info}
            )
            return {
                "ok": True,
                "op": "reset",
                "settlement": info,
                **exported,
                **self._budget_snapshot(),
            }

        if op == "exec":
            files = req.get("files")
            if not isinstance(files, list) or not files:
                return {"ok": False, "error": "exec requires non-empty files snapshot"}
            self.executions_used += 1
            parts: list[str] = []
            sources_meta: list[dict[str, Any]] = []
            for item in files:
                path = str(item.get("path") or "")
                code = str(item.get("code") or "")
                sha = str(item.get("sha256") or "")
                parts.append(f"# --- source: {path} ---\n{code}")
                sources_meta.append({"path": path, "sha256": sha})
            combined_code = "\n\n".join(parts) + "\n"
            entry_name = str(files[-1].get("path") or "submission/solution.py")

            exec_res = await asyncio.to_thread(
                self.executor.run_snippet,
                combined_code,
                filename=entry_name,
                timeout_s=self.snippet_timeout_s,
            )

            # Capture post-execution observation unless a terminal code froze the scene.
            obs = self.adapter.last_obs
            if self.bridge.terminal is None:
                try:
                    obs = await asyncio.to_thread(self.adapter.get_observation)
                except Exception:
                    pass
            result_meta = {
                "op": "exec",
                "ok": exec_res["ok"],
                "error": exec_res["error"],
                "terminal": exec_res["terminal"],
                **self._budget_snapshot(),
            }
            exported = await asyncio.to_thread(
                self.exporter.export,
                obs,
                code=combined_code,
                sources=sources_meta,
                stdout=exec_res["stdout"],
                stderr=exec_res["stderr"],
                result_meta=result_meta,
            )
            return {
                "ok": exec_res["ok"],
                "op": "exec",
                "stdout": exec_res["stdout"][-8000:],
                "stderr": exec_res["stderr"][-8000:],
                "error": exec_res["error"],
                "terminal": exec_res["terminal"],
                **exported,
                **self._budget_snapshot(),
            }

        return {"ok": False, "error": f"Unknown IPC op: {op!r}"}

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                reqs = sorted(self.ipc_dir.glob("req-*.json"))
            except OSError:
                reqs = []
            for req_path in reqs:
                if self._stop.is_set():
                    break
                stem = req_path.stem
                req_id = stem.removeprefix("req-")
                res_path = self.ipc_dir / f"res-{req_id}.json"
                try:
                    payload = json.loads(req_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    payload = {"op": "__invalid__", "error": str(exc)}
                finally:
                    try:
                        req_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                try:
                    reply = await self.handle_request(payload)
                except Exception as exc:
                    reply = {"ok": False, "error": f"IPC handler error: {exc}"}
                _atomic_write_json(res_path, reply)
            await asyncio.sleep(0.02)

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="embodiedevo-file-ipc")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
