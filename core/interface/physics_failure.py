"""Identify numerical failures while advancing a live native scene."""

import re


class RolloutFailure(RuntimeError):
    """An active simulation cannot safely serve another control frame."""

    kind = "runtime"


class RolloutPhysicsFailure(RolloutFailure):
    """The native scene reported a numerical or physical failure."""

    kind = "physics"


def runtime_failure(error):
    """Recognize loss of a running engine, not policy, input or storage errors."""
    message = f"{type(error).__name__}: {error}"
    if isinstance(error, (ConnectionError, TimeoutError, EOFError, FileNotFoundError, MemoryError)):
        return RolloutFailure(message)
    if re.search(r"native runtime crashed|worker disconnected|worker exited|runtime command loop is closed|"
                 r"cuda(?: error| driver|ErrorMemoryAllocation|_ERROR_)|out of memory|device lost|"
                 r"illegal memory access|broken pipe|failed to create volume", message, re.I):
        return RolloutFailure(message)
    return None


_HOST_FAULT = re.compile(
    r"out of memory|no space left|disk quota|device lost|illegal memory access|"
    r"cuda driver|cuda initialization|cuda error|resource temporarily unavailable|"
    r"failed to create volume|cudaErrorMemoryAllocation|CUDA_ERROR_OUT_OF_MEMORY",
    re.IGNORECASE,
)
_POSE_READERS = {
    ("roboevolve.scene.actor.actors.articulation", "get_link_poses"),
    ("roboevolve.scene.actor.actors.articulation", "_read_poses"),
    ("roboevolve.scene.actor.actors.articulation", "get_points"),
    ("roboevolve.scene.actor.actors.base_actor", "get_poses"),
    ("roboevolve.engine.renderer._isaaclab.camera", "prepare_capture"),
}


def physics_failure(error):
    """Return the native diagnosis from the error or its preserved cause."""
    seen = set()
    diagnosis = None
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        message = str(error)
        if isinstance(error, (MemoryError, ConnectionError)) or _HOST_FAULT.search(message):
            return None
        diagnosis = _native_physics_failure(error, message) or diagnosis
        cause = error.__cause__
        error = error.__context__ if cause is None and not error.__suppress_context__ else cause
    return diagnosis


def _native_physics_failure(error, message):
    from roboevolve.engine.physics.backend import PhysicsStepError

    if isinstance(error, PhysicsStepError):
        return f"{type(error).__name__}: {message}"
    frames = set()
    trace = error.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        frames.add((frame.f_globals.get("__name__"), frame.f_code.co_name))
        trace = trace.tb_next
    if isinstance(error, (RuntimeError, ArithmeticError)) and ("roboevolve.engine.context", "step") in frames:
        return f"{type(error).__name__}: {message}"
    if ("roboevolve.utils.pose", "_normalize") in frames and _POSE_READERS & frames:
        if isinstance(error, ValueError) and message == "Pose quaternion must be finite and nonzero.":
            return f"Invalid simulated pose: {message}"
    if type(error).__module__ == "pyo3_runtime" and type(error).__name__ == "PanicException":
        if any(f"`Err` value: {kind} {{" in message
               for kind in ("MaxNumStepReached", "StepSizeUnderflow", "StiffnessDetected")):
            return f"Numerical solver limit: {message}"
    return None
