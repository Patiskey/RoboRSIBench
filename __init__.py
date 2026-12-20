"""RoboRSIBench 工具的 World 级注册入口。"""


def register(manager):
    from plugin.common import FunctionTool, ToolSpec

    from .core.interface.kinematics import describe_arm, ee_joint_frame

    manager.load_modules(("check", "RoboRSIBench.core.navigation"))
    manager.register(FunctionTool(ToolSpec("exam.kinematics"), describe_arm))
    manager.register(FunctionTool(ToolSpec("exam.plan_ee"), ee_joint_frame))
    tools = manager.create_extension("exam", "plugin.RoboRSIBench.core.interface.native:ExamTools", manager=manager,
                                     navigation=manager.extension("explored_navigation"))
    for name in ("result", "observe", "read", "step"):
        manager.register(FunctionTool(ToolSpec(f"exam.{name}"), getattr(tools, name)))
