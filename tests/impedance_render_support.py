"""Draw impedance's images, from layers a test gives as SVG or with KiCad."""

from collections.abc import Mapping
from typing import Any, Optional

from impedance.model import Bounds
from impedance.render import Rasterizer, SectionRenderer, ThemeContext, open_renderer
from kicad_backend import BackendError, swig

from .native_kicad_support import editor_backend

SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="240mm" height="120mm" '
    'viewBox="0 0 24000 12000"><path d="M 10000,4000 L 11000,4000" '
    'fill="none" stroke="#c83434" stroke-width="20"/></svg>'
)
THEME = ThemeContext("_builtin_default", "#001023")


class LayerSvgs:
    """A backend's layer plotter whose layers are given; the others are ``SVG``.

    ``plotted`` lists the layers it was asked for, and ``failure`` is what KiCad
    could not do, if anything.
    """

    def __init__(
        self,
        layers: Optional[Mapping[str, str]] = None,
        copper_layers: tuple[str, ...] = ("F.Cu", "B.Cu"),
        edges_nm: Optional[Bounds] = None,
        extent_nm: Optional[Bounds] = None,
    ) -> None:
        self.layers = dict(layers or {})
        self.copper_layers = copper_layers
        self.edges_nm, self.extent_nm = edges_nm, extent_nm
        self.plotted: list[str] = []
        self.failure = ""
        self.closed = 0

    def plot(self, layer: str) -> str:
        """Return the layer's SVG."""
        if self.closed:
            raise RuntimeError("The layer plotter is closed.")
        self.plotted.append(layer)
        if self.failure:
            raise BackendError(self.failure)
        return self.layers.get(layer, SVG)

    def close(self) -> None:
        """Count how often it was closed."""
        self.closed += 1


def section_renderer(
    plotter: Optional[LayerSvgs] = None,
    rasterizer: Optional[Rasterizer] = None,
    kind: type[SectionRenderer] = SectionRenderer,
) -> SectionRenderer:
    """Draw from ``plotter``'s layers, in the theme ``fixed_theme`` keeps selected."""
    return kind(plotter or LayerSvgs(), "settings", THEME, rasterizer)


def native_renderer(board: Any, pcbnew: Any) -> SectionRenderer:
    """Draw from KiCad's plots of ``board``, as if the PCB editor had it open."""
    backend = editor_backend(swig, pcbnew, board)
    return open_renderer(backend, backend.settings_dir())
