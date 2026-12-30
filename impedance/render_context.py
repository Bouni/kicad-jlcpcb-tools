"""Share the native capture-layer policy without importing plotting machinery."""

from functools import lru_cache

NONCOPPER_CONTEXT_LAYERS = ("B.SilkS", "F.SilkS", "Edge.Cuts")
CONTEXT_POLICY_VERSION = 1
_COPPER_LAYERS = frozenset(("F.Cu", "B.Cu", *(f"In{i}.Cu" for i in range(1, 31))))
_UNPLOTTED_LAYERS = frozenset(
    (
        *(
            f"{side}.{name}"
            for side in "FB"
            for name in ("Adhes", "Paste", "Mask", "CrtYd", "Fab")
        ),
        *(f"{name}.User" for name in ("Dwgs", "Cmts", "Eco1", "Eco2")),
        *(f"User.{i}" for i in range(1, 46)),
        "Margin",
        "Rescue",
    )
)


@lru_cache
def unplotted_layers(copper_names: tuple[str, ...]) -> frozenset[str]:
    """Name the layers no capture shows on a board with these copper layers.

    What lies on them alone is no context. The names are KiCad's canonical ones,
    as board files hold them. A layer not named here, such as one a later KiCad
    adds, is context. Boards with the same copper layers share one set, which
    the backend's record cache holds in each of its keys.
    """
    return _UNPLOTTED_LAYERS | (_COPPER_LAYERS - set(copper_names))
