import numpy as np
import pytest

from photonfinder.aberration import GAP, GAP_VALUE, build_mosaic, panel_at, panel_size_for, source_pixel


def _ramp(height, width, channels=None):
    """Every pixel holds a distinct value, so a crop shows where it was cut from."""
    data = np.arange(height * width, dtype=np.int32).reshape(height, width)
    if channels:
        data = np.stack([data + c for c in range(channels)], axis=-1)
    return data


def test_panels_take_the_corners_edges_and_centre():
    image = _ramp(1000, 1500)
    mosaic, panels = build_mosaic(image, 100)

    assert mosaic.shape == (3 * 100 + 2 * GAP, 3 * 100 + 2 * GAP)
    assert [(p.src_x, p.src_y) for p in panels] == [
        (0, 0), (700, 0), (1400, 0),
        (0, 450), (700, 450), (1400, 450),
        (0, 900), (700, 900), (1400, 900),
    ]
    for p in panels:
        np.testing.assert_array_equal(mosaic[p.y:p.y + 100, p.x:p.x + 100],
                                      image[p.src_y:p.src_y + 100, p.src_x:p.src_x + 100])


def test_gaps_are_grey():
    mosaic, _ = build_mosaic(np.zeros((600, 600), dtype=np.uint8), 100)
    assert (mosaic[:, 100:100 + GAP] == GAP_VALUE).all()
    assert (mosaic[200 + GAP:200 + 2 * GAP, :] == GAP_VALUE).all()


def test_colour_images_keep_their_channels():
    image = _ramp(300, 300, channels=3).astype(np.uint8)
    mosaic, panels = build_mosaic(image, 50)
    assert mosaic.shape == (3 * 50 + 2 * GAP, 3 * 50 + 2 * GAP, 3)
    assert mosaic.dtype == np.uint8
    p = panels[8]
    np.testing.assert_array_equal(mosaic[p.y:p.y + 50, p.x:p.x + 50], image[250:, 250:])


@pytest.mark.parametrize("width, height, asked, used", [
    (6000, 4000, 256, 256),
    (600, 400, 256, 133),   # three panels must fit the short side
    (2, 2, 256, 1),
])
def test_panel_size_shrinks_to_fit(width, height, asked, used):
    assert panel_size_for(width, height, asked) == used


def test_small_images_get_panels_that_do_not_overlap():
    image = _ramp(90, 120)
    _, panels = build_mosaic(image, 256)
    assert {p.size for p in panels} == {30}
    assert [p.src_x for p in panels[:3]] == [0, 45, 90]
    assert [p.src_y for p in panels[::3]] == [0, 30, 60]


def test_mosaic_positions_map_back_to_image_pixels():
    image = _ramp(1000, 1500)
    mosaic, panels = build_mosaic(image, 100)
    for mx, my in [(0, 0), (99, 99), (104, 0), (250, 150), (307, 307)]:
        x, y = source_pixel(panels, mx, my)
        assert image[y, x] == mosaic[my, mx]
    assert source_pixel(panels, 101, 50) is None  # a gap
    assert source_pixel(panels, 50, 102) is None


def test_panel_at_finds_the_panel_under_a_point():
    _, panels = build_mosaic(np.zeros((1000, 1500)), 100)
    assert panel_at(panels, 250.5, 250.5) is panels[8]
    assert panel_at(panels, 102.0, 10.0) is None
    assert panels[4].source_centre() == (750, 500)
