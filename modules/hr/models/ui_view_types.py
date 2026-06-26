from fullfinity.engine.base import *


class UiViewHrTypes(Model):
    """Adds the OrgChart view type to UiView via _selection_add (rendered by the
    OrgChart React component in the admin app)."""

    __inherit__ = "UiView"

    _selection_add = {
        "type": ["OrgChart"],
    }
