# SPDX-License-Identifier: Apache-2.0
"""Action results that instruct the calling client, shared by the models that raise them.

Underscore-prefixed so it stays out of model discovery (it defines no Model); imported
by the models whose actions change more than the records in front of the user.
"""


def app_reload(message):
    """Tell the calling client to boot again, and say what happened once it has.

    Installing, updating or removing an app rewrites the database's model registry, its
    menus, its views and its access rules. Everything the running client cached about the
    app's *shape* is stale the moment that commits — so the ordinary ``{"type": "reload"}``
    result, which refetches the current view's records, is not enough here: it leaves the
    client rendering menus that no longer exist against models whose fields have changed,
    and the change only appears if the user happens to press F5. Only a full boot is
    correct, and it has to be the action's own result rather than a timer the button sets
    after firing, so it happens exactly when the operation has actually committed.

    Reserve it for that: an operation that changes what the application IS. An action that
    merely changed records wants ``{"type": "reload"}``.
    """
    return {"type": "app_reload", "notify": message}
