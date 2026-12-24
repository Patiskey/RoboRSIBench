"""Independently loadable RoboEvolve navigation plugin."""


def register(manager):
    from plugin.common import FunctionTool, ToolSpec

    service = manager.create_extension(
        "explored_navigation", "plugin.RoboRSIBench.core.navigation.service:Navigation"
    )
    manager.register(FunctionTool(ToolSpec("navigation.map"), service.map))
