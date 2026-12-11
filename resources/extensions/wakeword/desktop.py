"""Local declaration for the running Desktop's Voice controller."""

from vbot_extension_sdk.desktop import DesktopExtensionAPI


def register(api: DesktopExtensionAPI) -> None:
    from desktop.wakeword.sharing import WakewordRouting

    api.register_capability(
        "routing",
        "Wakeword routing",
        WakewordRouting,
        description=(
            "Let this server read wake phrases and change which Agent and Session receive "
            "spoken commands on this server. This does not grant microphone or audio access."
        ),
    )
