"""Independently loadable RoboEvolve navigation plugin."""


def register(manager):
    from plugin.common import FunctionTool, ToolSpec

    service = manager.create_extension(
        "explored_navigation", "plugin.RoboRSIBench.core.navigation.service:Navigation"
    )
    manager.register(FunctionTool(ToolSpec("navigation.map"), service.map))


def velocity_action(args):
    """Translate the velocity shorthand to the public native action representation."""
    if set(args) != {"vx", "wz", "steps"}:
        raise ValueError("Expected vx, wz, and steps")
    vx, wz = args["vx"], args["wz"]
    if any(type(v) not in (int, float) for v in (vx, wz)):
        raise ValueError("Expected scalar body velocities")
    if vx != 0 and wz != 0:
        raise ValueError("navigation.velocity requires vx=0 for turning or wz=0 for straight motion")
    return {
        "groups": {"chassis": {"action_type": "twist", "values": [vx, wz]}},
        "steps": args["steps"],
    }
