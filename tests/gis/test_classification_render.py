from io import BytesIO

import numpy as np
import rasterio
from PIL import Image
from rasterio.transform import from_origin

from utils.gis.classification_render import render_classification_png


def test_render_preserves_nearest_pixel_colors_and_transparency(tmp_path):
    classes = tmp_path / "classes.tif"
    valid_mask = tmp_path / "valid_mask.tif"
    profile = {
        "driver": "GTiff",
        "width": 4,
        "height": 4,
        "count": 1,
        "dtype": "uint8",
        "crs": "EPSG:3857",
        "transform": from_origin(0, 4, 1, 1),
    }
    class_pixels = [
        [1, 2, 3, 4],
        [2, 1, 5, 0],
        [5, 4, 3, 2],
        [0, 1, 2, 3],
    ]
    mask_pixels = [
        [1, 1, 1, 1],
        [1, 0, 1, 1],
        [1, 1, 1, 1],
        [1, 1, 1, 1],
    ]
    for path, pixels in ((classes, class_pixels), (valid_mask, mask_pixels)):
        with rasterio.open(path, "w", **profile) as dataset:
            dataset.write(np.array(pixels, dtype=np.uint8), 1)

    png = render_classification_png(
        str(classes),
        str(valid_mask),
        bbox="-2,0,4,6",
        width=3,
        height=3,
        srs="EPSG:3857",
        classes=[0, 1],
    )

    with Image.open(BytesIO(png)) as image:
        assert image.size == (3, 3)
        np.testing.assert_array_equal(
            np.asarray(image.convert("RGBA")),
            [
                [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 0, 0)],
                [(0, 0, 0, 0), (0, 0, 255, 0), (0, 0, 0, 180)],
                [(0, 0, 0, 0), (0, 0, 255, 180), (128, 128, 128, 0)],
            ],
        )

    # The map's five enabled legend entries leave valid background and NoData transparent.
    all_five = render_classification_png(
        str(classes), str(valid_mask), bbox="0,0,4,4", width=4, height=4, srs="EPSG:3857", classes=[1, 2, 3, 4, 5],
    )
    with Image.open(BytesIO(all_five)) as image:
        assert [image.getpixel(point) for point in ((0, 0), (1, 0), (2, 0), (3, 0), (2, 1))] == [
            (0, 0, 255, 180), (0, 128, 0, 180), (128, 128, 128, 180), (0, 255, 0, 180), (255, 0, 0, 180),
        ]
        assert image.getpixel((3, 1))[3] == 0  # Valid class 0, included in area statistics.
        assert image.getpixel((1, 1))[3] == 0  # Invalid pixel with class 1.
