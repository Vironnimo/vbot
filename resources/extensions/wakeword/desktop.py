"""Local declaration for the running Desktop's Voice controller."""

from vbot_extension_sdk.desktop import DesktopExtensionAPI


def register(api: DesktopExtensionAPI) -> None:
    from desktop.wakeword.sharing import WakewordRouting

    api.register_capability(
        "routing",
        "Wakeword routing",
        WakewordRouting,
        description="Read wake phrases and set their command destinations on the connected server.",
    )
