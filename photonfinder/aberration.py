"""Aberration inspector: a 3x3 mosaic of an image's corners, edge midpoints and centre.

Pure numpy, no Qt: the viewer cuts the panels from the image it shows and maps positions in
the mosaic back to image pixels.
"""
from dataclasses import dataclass

import numpy as np

PANEL_SIZES = (128, 256, 384, 512)
DEFAULT_PANEL_SIZE = 256
GAP = 4
GAP_VALUE = 128  # mid-grey, in the display's uint8 range


@dataclass(frozen=True)
class Panel:
    """One crop: *size* x *size* image pixels from (src_x, src_y), drawn at (x, y) in the mosaic."""
    x: int
    y: int
    src_x: int
    src_y: int
    size: int

    def contains(self, mx: int, my: int) -> bool:
        return self.x <= mx < self.x + self.size and self.y <= my < self.y + self.size

    def to_source(self, mx: int, my: int) -> tuple[int, int]:
        return self.src_x + mx - self.x, self.src_y + my - self.y

    def source_centre(self) -> tuple[float, float]:
        return self.src_x + self.size / 2, self.src_y + self.size / 2


def panel_size_for(width: int, height: int, panel_size: int) -> int:
    """The panel size used for an image: smaller than asked when three panels would not fit."""
    return max(1, min(panel_size, width // 3, height // 3))


def build_mosaic(display: np.ndarray, panel_size: int, gap: int = GAP,
                 gap_value: int = GAP_VALUE) -> tuple[np.ndarray, list[Panel]]:
    """Assemble the 3x3 mosaic of *display*, (H, W) or (H, W, C).

    Rows and columns take the start, the middle and the end of the image, so the corner panels
    touch the image's corners. Returns the mosaic, of *display*'s dtype, and its panels in
    reading order.
    """
    height, width = display.shape[:2]
    size = panel_size_for(width, height, panel_size)
    xs = (0, (width - size) // 2, width - size)
    ys = (0, (height - size) // 2, height - size)
    side = 3 * size + 2 * gap
    mosaic = np.full((side, side) + display.shape[2:], gap_value, dtype=display.dtype)
    panels = []
    for row, src_y in enumerate(ys):
        for col, src_x in enumerate(xs):
            x, y = col * (size + gap), row * (size + gap)
            mosaic[y:y + size, x:x + size] = display[src_y:src_y + size, src_x:src_x + size]
            panels.append(Panel(x, y, src_x, src_y, size))
    return mosaic, panels


def source_pixel(panels: list[Panel], mx: int, my: int) -> tuple[int, int] | None:
    """The image pixel under mosaic position (mx, my); None over a gap."""
    for panel in panels:
        if panel.contains(mx, my):
            return panel.to_source(mx, my)
    return None


def panel_at(panels: list[Panel], mx: float, my: float) -> Panel | None:
    for panel in panels:
        if panel.contains(int(mx), int(my)):
            return panel
    return None
