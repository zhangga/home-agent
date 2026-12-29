"""Optional, explicitly registered integrations. Importing this package starts nothing."""

CATALOG = {"home_assistant": "Home Assistant", "home_car": "理想 i6"}
PARENTS = {"home_car": "home_assistant"}


class PluginError(Exception):
    """A message safe to show in the local admin console."""


def implementation(key: str):
    if key == "home_assistant":
        from . import home_assistant

        return home_assistant
    if key == "home_car":
        from . import home_car

        return home_car
    raise PluginError("未知插件。")
