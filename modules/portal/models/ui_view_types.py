from fullfinity.engine.base import *


class UiViewPortalTypes(Model):
    """Adds portal-specific view types to UiView via _selection_add."""

    __inherit__ = "UiView"

    _selection_add = {
        "type": ["PortalList", "PortalDetail"],
    }
