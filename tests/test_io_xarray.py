"""tests rio_tiler.io.xarray.XarrayReader"""

import os
from datetime import datetime
from unittest.mock import patch

import morecantile
import numpy
import pytest
import rioxarray
import xarray
from rasterio.crs import CRS as rioCRS
from rasterio.transform import from_bounds

from rio_tiler.errors import InvalidGeographicBounds, MaxArraySizeError, MissingCRS
from rio_tiler.io import Reader, XarrayReader

PREFIX = os.path.join(os.path.dirname(__file__), "fixtures")

# Simple COG created with
# arr = numpy.arange(0.0, 33 * 35 * 2, dtype="float32").reshape(2, 33, 35)
# data = xarray.DataArray(
#     arr,
#     dims=("time", "y", "x"),
#     coords={
#         "x": numpy.arange(-170, 180, 10),
#         "y": numpy.arange(85, -80, -5),
#         "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
#     },
# )
# data.attrs.update({"valid_min": arr.min(), "valid_max": arr.max()})
# data.rio.write_crs("epsg:4326", inplace=True)

# ds = data.to_dataset(name="dataset")
# da = ds["dataset"].sel(time="2022-01-01")
# da.rio.to_raster("gradient.tif")
COGEO = os.path.join(PREFIX, "cog_gradient.tif")


def test_xarray_reader():
    """test XarrayReader."""
    arr = numpy.arange(0.0, 33 * 35 * 2, dtype="float32").reshape(2, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
        },
    )
    minv, maxv = float(arr.min()), float(arr.max())
    data.attrs.update({"valid_min": minv, "valid_max": maxv})
    data.time.attrs["standard_name"] = "time"

    data.rio.write_crs("epsg:4326", inplace=True)
    with XarrayReader(data) as dst:
        assert dst.get_minzoom() == dst.get_maxzoom() == 0
        info = dst.info()
        assert info.bounds == dst.bounds
        crs = info.crs
        assert rioCRS.from_user_input(crs) == dst.crs
        assert info.band_metadata == [
            ("b1", {"standard_name": "time"}),
            ("b2", {"standard_name": "time"}),
        ]
        assert info.band_descriptions == [
            ("b1", "2022-01-01T00:00:00.000000"),
            ("b2", "2022-01-02T00:00:00.000000"),
        ]
        assert info.height == 33
        assert info.width == 35
        assert info.count == 2
        assert info.attrs
        assert info.minmax == [(minv, maxv), (minv, maxv)]

        stats = dst.statistics()
        assert list(stats) == [
            "b1",
            "b2",
        ]
        assert stats["b1"].min == 0.0

        stats = dst.statistics(indexes=1)
        assert list(stats) == ["b1"]
        assert stats["b1"].description == "2022-01-01T00:00:00.000000"

        stats = dst.statistics(indexes=2)
        assert list(stats) == ["b1"]
        assert stats["b1"].description == "2022-01-02T00:00:00.000000"

        stats = dst.statistics(indexes=(1, 2))
        assert list(stats) == [
            "b1",
            "b2",
        ]

        with pytest.raises(IndexError, match="band index 0 out of range"):
            stats = dst.statistics(indexes=(0,))

        with pytest.raises(IndexError, match="band index 0 out of range"):
            stats = dst.statistics(indexes=0)

        with pytest.raises(IndexError, match="band index 1000 out of range"):
            stats = dst.statistics(indexes=(1, 1000))

        with pytest.raises(IndexError, match="band index 1000 out of range"):
            dst.tile(0, 0, 0, indexes=1000)

        img = dst.tile(0, 0, 0)
        assert img.array.shape[0] == 2
        assert img.width == 256
        assert img.height == 256
        assert img.array.dtype == numpy.float32
        assert img.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]
        assert img.dataset_statistics == ((arr.min(), arr.max()), (arr.min(), arr.max()))

        img = dst.tile(0, 0, 0, indexes=2)
        assert img.array.shape[0] == 1
        assert img.band_descriptions == [
            "2022-01-02T00:00:00.000000",
        ]

        img = dst.tile(0, 0, 0, out_dtype="uint8")
        assert img.array.dtype == numpy.uint8

        # Tests for auto_expand
        # Test that a high-zoom tile will error with auto_expand=False
        tms = morecantile.tms.get("WebMercatorQuad")
        zoom = 10
        x, y = tms.xy(-170, -80)
        tile = tms._tile(x, y, zoom)
        bounds = tms.xy_bounds(tile)
        with pytest.raises(rioxarray.exceptions.OneDimensionalRaster) as error:
            dst.tile(tile.x, tile.y, zoom, auto_expand=False)
        assert "At least one of the clipped raster x,y coordinates" in str(error.value)

        # Test that a high-zoom tile will succeed with auto_expand=True (and that is the default)
        img = dst.tile(tile.x, tile.y, zoom, indexes=1)
        assert img.array.shape[0] == 1
        assert img.width == 256
        assert img.height == 256
        assert img.bounds == bounds
        assert img.dataset_statistics == ((arr.min(), arr.max()),)

        img = dst.part((-160, -80, 160, 80), indexes=1)
        assert img.crs == "epsg:4326"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.array.shape == (1, 32, 32)
        assert img.array.dtype == numpy.float32

        img = dst.part((-160, -80, 160, 80), out_dtype="uint8")
        assert img.array.dtype == numpy.uint8

        img = dst.part((-160, -80, 160, 80), dst_crs="epsg:3857", indexes=1)
        assert img.crs == "epsg:3857"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.array.shape == (1, 29, 33)

        img = dst.part((-160, -80, 160, 80), max_size=15, indexes=1)
        assert img.array.shape == (1, 15, 15)

        img = dst.part((-160, -80, 160, 80), width=40, height=35, indexes=1)
        assert img.array.shape == (1, 35, 40)

        img = dst.part(
            (-160, -80, 160, 80), max_size=15, resampling_method="bilinear", indexes=1
        )
        assert img.array.shape == (1, 15, 15)

        img = dst.preview()
        assert img.crs == "epsg:4326"
        assert img.array.shape[0] == 2
        assert img.array.dtype == numpy.float32
        assert img.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]
        assert img.array.shape == (2, 33, 35)

        img = dst.preview(out_dtype="uint8")
        assert img.array.dtype == numpy.uint8

        img = dst.preview(indexes=1)
        assert img.crs == "epsg:4326"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.array.shape == (1, 33, 35)

        img = dst.preview(dst_crs="epsg:3857", indexes=2)
        assert img.crs == "epsg:3857"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-02T00:00:00.000000"]
        assert img.array.shape == (1, 32, 36)

        img = dst.preview(max_size=None, indexes=1)
        assert img.array.shape == (1, 33, 35)

        img = dst.preview(max_size=15, indexes=1)
        assert img.array.shape == (1, 15, 15)

        img = dst.preview(max_size=15, resampling_method="bilinear", indexes=1)
        assert img.array.shape == (1, 15, 15)

        img = dst.preview(height=25, width=25, max_size=None, indexes=1)
        assert img.array.shape == (1, 25, 25)

        pt = dst.point(0, 0)
        assert pt.array.shape[0] == 2
        assert pt.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]
        assert pt.coordinates
        assert pt.pixel_location
        assert pt.array.dtype == numpy.float32

        pt = dst.point(0, 0, out_dtype="uint8")
        assert pt.array.dtype == numpy.uint8

        xys = [[0, 2.499], [0, 2.501], [-4.999, 0], [-5.001, 0], [-170, 80]]
        for xy in xys:
            x = xy[0]
            y = xy[1]
            pt = dst.point(x, y)
            numpy.testing.assert_array_equal(
                pt.data, data.sel(x=x, y=y, method="nearest").to_numpy()
            )

        pt = dst.point(0, 0, indexes=2)
        assert pt.array.shape[0] == 1
        assert pt.band_descriptions == ["2022-01-02T00:00:00.000000"]
        assert pt.coordinates
        xys = [[0, 2.499], [0, 2.501], [-4.999, 0], [-5.001, 0], [-170, 80]]
        for xy in xys:
            x = xy[0]
            y = xy[1]
            pt = dst.point(x, y)
            assert pt.data[0] == data.sel(
                time="2022-01-01T00:00:00.000000", x=x, y=y, method="nearest"
            )

        feat = {
            "type": "Feature",
            "properties": {},
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [-92.46093749999999, 72.91963546581484],
                        [-148.0078125, 33.137551192346145],
                        [-143.08593749999997, -28.613459424004414],
                        [43.9453125, -47.04018214480665],
                        [142.734375, -12.897489183755892],
                        [157.5, 68.13885164925573],
                        [58.71093750000001, 74.95939165894974],
                        [-40.42968749999999, 75.14077784070429],
                        [-92.46093749999999, 72.91963546581484],
                    ]
                ],
            },
        }
        img = dst.feature(feat)
        assert img.array.shape[0] == 2
        assert img.array.dtype == numpy.float32
        assert img.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]
        assert img.array.shape == (2, 24, 31)

        img = dst.feature(feat, out_dtype="uint8")
        assert img.array.shape[0] == 2
        assert img.array.dtype == numpy.uint8

        img = dst.feature(feat, indexes=2)
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-02T00:00:00.000000"]
        assert img.array.shape == (1, 24, 31)

        img = dst.feature(feat, dst_crs="epsg:3857", indexes=1)
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.crs == "epsg:3857"
        assert img.array.shape == (1, 19, 34)

        img = dst.feature(feat, max_size=15, indexes=1)
        assert img.array.shape == (1, 12, 15)

        img = dst.feature(feat, width=50, height=45, indexes=1)
        assert img.array.shape == (1, 45, 50)

    # Select the first value
    da = data[0]
    assert da.ndim == 2
    with XarrayReader(da) as dst:
        assert dst.band_descriptions == ["2022-01-01T00:00:00.000000"]
        info = dst.info()
        assert info.band_descriptions == [("b1", "2022-01-01T00:00:00.000000")]

        stats = dst.statistics()
        assert stats["b1"]
        assert stats["b1"].min == 0.0

        img = dst.tile(0, 0, 0)
        assert img.array.shape[0] == 1
        assert img.width == 256
        assert img.height == 256
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.dataset_statistics == ((arr.min(), arr.max()),)

    arr = numpy.zeros((1, 1000, 2000))
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(50, 80, 0.015),
            "y": numpy.arange(10, 20, 0.01),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.attrs.update(
        {
            "valid_min": 0,
            "valid_max": 10,
            "valid_range": numpy.array([arr.min(), arr.max()]),
        }
    )

    data.rio.write_crs("epsg:4326", inplace=True)
    with XarrayReader(data) as dst:
        assert dst.get_minzoom() == 5
        assert dst.get_maxzoom() == 7
        info = dst.info()
        assert info
        assert info.model_dump()
        assert info.model_dump(mode="json")
        assert info.model_dump_json()


def test_xarray_reader_external_nodata():
    """test XarrayReader."""
    # Create a 360/180 dataset that covers the whole world
    arr = numpy.arange(0.0, 360 * 180).reshape(1, 180, 360)
    arr[:, 0:50, 0:50] = 0  # we set the top-left corner to 0

    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-179.5, 180.5, 1),
            "y": numpy.arange(89.5, -90.5, -1),
            "time": [datetime(2022, 1, 1)],
        },
    )

    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})

    data.rio.write_crs("epsg:4326", inplace=True)
    assert data.rio.nodata is None
    with pytest.warns(
        UserWarning,
        match="Adjusting dataset latitudes to avoid re-projection overflow",
    ):
        with XarrayReader(data) as dst:
            info = dst.info()
            assert info.height == 180
            assert info.width == 360
            assert info.count == 1

            # TILE
            img = dst.tile(0, 0, 1)
            assert img._mask.all()
            assert img.data[0, 0, 0] == 0
            assert img.data[0, 100, 100]
            assert dst.input.rio.nodata is None

            # overwrite the nodata value to 0
            img = dst.tile(0, 0, 1, nodata=0)
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 100, 100]  # pixel 100,100 shouldn't be masked
            assert dst.input.rio.nodata is None

            # PART
            img = dst.part((-160, -80, 160, 80))
            assert img._mask.all()
            assert img.data[0, 0, 0] == 0
            assert img.data[0, 100, 100]
            assert dst.input.rio.nodata is None

            # overwrite the nodata value to 0
            img = dst.part((-160, -80, 160, 80), nodata=0)
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 100, 100]  # pixel 100,100 shouldn't be masked

            # POINT
            pt = dst.point(-179, 89)
            assert pt._mask[0]
            assert dst.input.rio.nodata is None

            # overwrite the nodata value to 0
            pt = dst.point(-179, 89, nodata=0)
            assert pt.array.shape[0] == 1
            assert not pt._mask[0]
            assert dst.input.rio.nodata is None

            feat = {
                "type": "Feature",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-180.0, 0],
                            [-180.0, 85.0511287798066],
                            [0, 85.0511287798066],
                            [0, 6.023673383202919e-13],
                            [-180.0, 0],
                        ]
                    ],
                },
                "properties": {"title": "XYZ tile (0, 0, 1)"},
            }

            # FEATURE
            img = dst.feature(feat)
            assert img._mask.all()
            assert img.data[0, 0, 0] == 0
            assert img.data[0, 50, 100]
            assert dst.input.rio.nodata is None

            # overwrite the nodata value to 0
            img = dst.feature(feat, nodata=0)
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 50, 100]  # pixel 50,100 shouldn't be masked
            assert dst.input.rio.nodata is None


def test_xarray_reader_internal_nodata():
    """test XarrayReader."""
    # Create a 360/180 dataset that covers the whole world
    arr = numpy.arange(0.0, 360 * 180).reshape(1, 180, 360)
    arr[:, 0:50, 0:50] = 0  # we set the top-left corner to 0

    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-179.5, 180.5, 1),
            "y": numpy.arange(89.5, -90.5, -1),
            "time": [datetime(2022, 1, 1)],
        },
        attrs={
            "missing_value": 0,
        },
    )

    data.rio.write_crs("epsg:4326", inplace=True)
    assert data.rio.nodata is not None

    with pytest.warns(
        UserWarning,
        match="Adjusting dataset latitudes to avoid re-projection overflow",
    ):
        with XarrayReader(data) as dst:
            # TILE
            img = dst.tile(0, 0, 1)
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 100, 100]  # pixel 100,100 shouldn't be masked

            # PART
            img = dst.part((-160, -80, 160, 80))
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 100, 100]  # pixel 100,100 shouldn't be masked

            # POINT
            pt = dst.point(-179, 89)
            assert pt.array.shape[0] == 1
            assert not pt._mask[0]

            feat = {
                "type": "Feature",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-180.0, 0],
                            [-180.0, 85.0511287798066],
                            [0, 85.0511287798066],
                            [0, 6.023673383202919e-13],
                            [-180.0, 0],
                        ]
                    ],
                },
                "properties": {"title": "XYZ tile (0, 0, 1)"},
            }

            # FEATURE
            img = dst.feature(feat)
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 50, 100]  # pixel 50,100 shouldn't be masked


def test_xarray_reader_resampling():
    """test XarrayReader."""
    arr = numpy.arange(0.0, 33 * 35).reshape(1, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})

    data.rio.write_crs("epsg:4326", inplace=True)

    with XarrayReader(data) as dst:
        # TILE
        # default nearest
        img = dst.tile(0, 0, 1)
        img_cubic = dst.tile(0, 0, 1, reproject_method="cubic")
        assert not numpy.array_equal(img.array, img_cubic.array)

        # PART
        img = dst.part((-160, -80, 160, 80), dst_crs="epsg:3857")
        img_cubic = dst.part(
            (-160, -80, 160, 80), dst_crs="epsg:3857", reproject_method="cubic"
        )
        assert not numpy.array_equal(img.array, img_cubic.array)

        feat = {
            "type": "Feature",
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [-180.0, 0],
                        [-180.0, 85.0511287798066],
                        [0, 85.0511287798066],
                        [0, 6.023673383202919e-13],
                        [-180.0, 0],
                    ]
                ],
            },
            "properties": {"title": "XYZ tile (0, 0, 1)"},
        }

        # FEATURE
        img = dst.feature(feat, dst_crs="epsg:3857")
        img_cubic = dst.feature(feat, dst_crs="epsg:3857", reproject_method="cubic")
        assert not numpy.array_equal(img.array, img_cubic.array)


def test_xarray_reader_no_crs():
    """Should raise MissingCRS."""
    arr = numpy.arange(0.0, 33 * 35).reshape(1, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})
    with pytest.raises(MissingCRS):
        with XarrayReader(data):
            pass


def test_xarray_reader_invalid_bounds_crs():
    """Should raise InvalidGeographicBounds."""
    arr = numpy.arange(0.0, 33 * 35).reshape(1, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(10, 360, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.rio.write_crs("epsg:4326", inplace=True)
    with pytest.raises(InvalidGeographicBounds):
        with XarrayReader(data):
            pass

    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(15, 180, 5),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.rio.write_crs("epsg:4326", inplace=True)
    with pytest.raises(InvalidGeographicBounds):
        with XarrayReader(data):
            pass

    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(15, 180, 5),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.rio.write_crs("epsg:4326", inplace=True)
    with pytest.raises(InvalidGeographicBounds):
        with XarrayReader(data):
            pass

    # Inverted bounds are still ok because rioxarray reorder the bounds
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.flip(numpy.arange(-170, 180, 10)),
            "y": numpy.flip(numpy.arange(-80, 85, 5)),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.rio.write_crs("epsg:4326", inplace=True)
    with XarrayReader(data):
        pass


def test_xarray_reader_global_bounds_float_precision():
    """Should not raise InvalidGeographicBounds when the half-cell allowance misses by a float residue."""
    # A 0.4 degree global grid has its outer cells centred on the poles and the
    # antimeridian, so rioxarray reports bounds half a cell outside WGS84:
    # (-180.2, -90.2, 180.2, 90.2). That is allowed. But coordinates built with
    # `numpy.arange`, as data providers commonly write them, carry a float
    # residue of a few 1e-12 degrees, and the allowance then misses by that much.
    y = numpy.arange(90, -90.4, -0.4)
    x = numpy.arange(-180, 180, 0.4)
    data = xarray.DataArray(
        numpy.zeros((len(y), len(x)), dtype="float32"),
        dims=("y", "x"),
        coords={"y": y, "x": x},
    )
    data.rio.write_crs("epsg:4326", inplace=True)

    with XarrayReader(data) as dst:
        assert dst.bounds[1] == pytest.approx(-90.2)
        assert dst.bounds[3] == pytest.approx(90.2)


def test_xarray_reader_global_bounds_float_precision_fine_grid():
    """Should tolerate the larger residue a fine grid accumulates."""
    # The residue grows with the number of steps, so a fixed epsilon does not
    # hold: a 0.0001 degree grid puts its south cell centre on
    # -90.00000000597538, six times past an absolute 1e-9. `math.isclose`
    # scales with the magnitude of the coordinate, which is where the noise
    # lives, and so covers this too. Only the y coordinate needs to be global
    # here; a full x would make the array too large to build.
    y = numpy.arange(90, -90.0001, -0.0001)
    x = numpy.arange(-180, 180, 0.0001)[:2]
    data = xarray.DataArray(
        numpy.zeros((len(y), len(x)), dtype="float32"),
        dims=("y", "x"),
        coords={"y": y, "x": x},
    )
    data.rio.write_crs("epsg:4326", inplace=True)

    with XarrayReader(data) as dst:
        assert dst.bounds[1] == pytest.approx(-90.00005)
        assert dst.bounds[3] == pytest.approx(90.00005)


def test_xarray_reader_no_dims():
    """test XarrayReader with 2D dataset."""
    arr = numpy.arange(0.0, 33 * 35).reshape(33, 35)
    data = xarray.DataArray(
        arr,
        dims=("y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
        },
    )
    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})

    data.rio.write_crs("epsg:4326", inplace=True)
    with XarrayReader(data) as dst:
        assert dst.get_minzoom() == dst.get_maxzoom() == 0
        info = dst.info()
        assert info.bounds == dst.bounds
        crs = info.crs
        assert rioCRS.from_user_input(crs) == dst.crs
        assert info.band_metadata == [("b1", {})]
        assert info.band_descriptions == [("b1", "b1")]
        assert info.height == 33
        assert info.width == 35
        assert info.count == 1
        assert info.attrs

        stats = dst.statistics()
        assert stats["b1"]
        assert stats["b1"].min == 0.0
        assert stats["b1"].description == "b1"

        stats = dst.statistics(indexes=1)
        assert stats["b1"]

        stats = dst.statistics(indexes=(1,))
        assert stats["b1"]

        stats = dst.statistics(indexes=[1])
        assert stats["b1"]

        with pytest.raises(
            IndexError, match=r"band index 2 out of range \(not in \(1,\)\)"
        ):
            stats = dst.statistics(indexes=2)

        with pytest.raises(
            IndexError, match=r"band index 2 out of range \(not in \(1,\)\)"
        ):
            stats = dst.statistics(indexes=(1, 2))

        with pytest.raises(IndexError, match="band index 0 out of range"):
            stats = dst.statistics(indexes=0)

        img = dst.tile(0, 0, 0)
        assert img.array.shape[0] == 1
        assert img.width == 256
        assert img.height == 256
        assert img.band_descriptions == ["b1"]
        assert img.dataset_statistics == ((arr.min(), arr.max()),)

        img = dst.part((-160, -80, 160, 80))
        assert img.array.shape[0] == 1
        assert img.width == 32
        assert img.height == 32
        assert img.band_descriptions == ["b1"]
        assert img.dataset_statistics == ((arr.min(), arr.max()),)

        pt = dst.point(0, 0)
        assert pt.array.shape[0] == 1
        assert img.band_descriptions == ["b1"]
        assert pt.coordinates
        xys = [[0, 2.499], [0, 2.501], [-4.999, 0], [-5.001, 0], [-170, 80]]
        for xy in xys:
            x = xy[0]
            y = xy[1]
            pt = dst.point(x, y)
            assert pt.data[0] == data.sel(x=x, y=y, method="nearest")


def test_xarray_reader_dims_order():
    """Make sure band names works with different coordinates order."""
    arr = numpy.arange(0.0, 33 * 35 * 2, dtype="float32").reshape(33, 35, 2)
    data = xarray.DataArray(
        arr,
        dims=("y", "x", "time"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
        },
    )
    data.attrs.update({"valid_min": arr.min(), "valid_max": arr.max()})
    data.rio.write_crs("epsg:4326", inplace=True)
    data = data.transpose("time", "y", "x")

    data = data.sel(time="2022-01-01")

    with XarrayReader(data) as dst:
        info = dst.info()
        assert info.band_descriptions == [("b1", "2022-01-01T00:00:00.000000")]
        pt = dst.point(0, 0)
        assert pt.band_descriptions == ["2022-01-01T00:00:00.000000"]


def test_xarray_reader_spatial_dims_last():
    """Make sure the reader rejects arrays where Y/X are not the last dimensions."""
    data = xarray.DataArray(
        numpy.arange(12, dtype="float32").reshape(3, 4),
        dims=("y", "x"),
        coords={"y": [2.5, 1.5, 0.5], "x": [0.5, 1.5, 2.5, 3.5]},
    )
    data.rio.write_crs("epsg:4326", inplace=True)

    with XarrayReader(data) as dst:
        assert dst.point(0.5, 1.5).array.tolist() == [4.0]

    with pytest.raises(rioxarray.exceptions.InvalidDimensionOrder):
        XarrayReader(data.transpose("x", "y"))

    data = data.expand_dims(time=[datetime(2022, 1, 1)], axis=2)
    assert data.dims == ("y", "x", "time")
    with pytest.raises(rioxarray.exceptions.InvalidDimensionOrder):
        XarrayReader(data)


def test_xarray_reader_Y_axis():
    """test XarrayReader with 2D dataset."""
    # Create a DataArray where the y coordinates are in increasing order
    # (this is the opposite of typical raster data)
    # This array will have a positive y resolution in the affine transform
    # and the data values increase with the y coordinates
    arr = numpy.arange(0, 33 * 35).reshape(1, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.attrs.update({"valid_min": arr.min(), "valid_max": arr.max()})
    data.rio.write_crs("epsg:4326", inplace=True)

    # make sure the data is inverted
    # y resolution is Positive and origin is bottom left
    left, bottom, right, top = data.rio._unordered_bounds()
    assert bottom > top
    assert data.rio.transform().e > 0

    with XarrayReader(data) as dst:
        assert dst.bounds == (left, top, right, bottom)
        img = dst.preview()
        assert img.bounds == dst.bounds
        assert img.array[0, 0, 0] > img.array[0, -1, -1]

        img = dst.tile(1, 1, 2)
        assert img.array[0, 0, 0] > img.array[0, -1, -1]

        pt = dst.point(0, 0)
        assert pt.array.shape[0] == 1
        assert pt.coordinates
        xys = [[0, 2.499], [0, 2.501], [-4.999, 0], [-5.001, 0], [-170, 80]]
        for xy in xys:
            x = xy[0]
            y = xy[1]
            pt = dst.point(x, y)
            assert pt.data[0] == data.sel(x=x, y=y, method="nearest")

    # Create a DataArray where the y coordinates are in decreasing order
    # (this is typical for raster data)
    # This array will have a negative y resolution in the affine transform
    # and the data values decrease with the y coordinates
    arr = numpy.arange(0, 33 * 35).reshape(1, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.flip(numpy.arange(-80, 85, 5)),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})
    data.rio.write_crs("epsg:4326", inplace=True)

    # make sure the data is NOT inverted
    # y resolution is Negative and origin is top left
    left, bottom, right, top = data.rio._unordered_bounds()
    assert bottom < top
    assert data.rio.transform().e < 0

    with XarrayReader(data) as dst:
        assert dst.bounds == (left, bottom, right, top)
        img = dst.preview()
        assert img.bounds == dst.bounds
        assert img.array[0, 0, 0] < img.array[0, -1, -1]

        img = dst.tile(1, 1, 2)
        assert img.array[0, 0, 0] < img.array[0, -1, -1]

        pt = dst.point(0, 0)
        assert pt.array.shape[0] == 1
        assert pt.coordinates
        xys = [[0, 2.499], [0, 2.501], [-4.999, 0], [-5.001, 0], [-170, 80]]
        for xy in xys:
            x = xy[0]
            y = xy[1]
            pt = dst.point(x, y)
            assert pt.data[0] == data.sel(x=x, y=y, method="nearest")


def test_xarray_reader_Y_axis_transform():
    """ImageData transform should match the (flipped) north-up array."""
    arr = numpy.arange(0, 33 * 35).reshape(1, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1)],
        },
    )
    data.rio.write_crs("epsg:4326", inplace=True)
    assert data.rio.transform().e > 0

    with XarrayReader(data) as dst:
        for img in [dst.preview(), dst.part((-90, -45, 90, 45)), dst.tile(1, 1, 2)]:
            # array is north-up so the transform should be too
            assert img.transform.e < 0
            assert img.transform == from_bounds(*img.bounds, img.width, img.height)

        img = dst.preview()
        # top-left pixel should be the northern-most row of the input
        lon, lat = img.transform * (0.5, 0.5)
        assert img.array[0, 0, 0] == data.sel(x=lon, y=lat, method="nearest")
        lon, lat = img.transform * (img.width - 0.5, img.height - 0.5)
        assert img.array[0, -1, -1] == data.sel(x=lon, y=lat, method="nearest")


def test_compare_readers():
    """Compare XarrayReader and Reader"""
    with pytest.warns(
        UserWarning,
        match="Adjusting dataset latitudes to avoid re-projection overflow",
    ):
        # Preview
        with rioxarray.open_rasterio(COGEO) as da:
            with XarrayReader(da) as src:
                img_xr = src.preview(nodata=0)

        with Reader(COGEO) as src:
            img_gdal = src.preview(nodata=0)

        assert img_xr.bounds == img_gdal.bounds
        numpy.testing.assert_array_equal(img_xr.array, img_gdal.array)

        # We cannot compare XarrayReader/Reader because in XarrayReader
        # We apply lon/lat correction
        # with rioxarray.open_rasterio(COGEO) as da:
        #     with XarrayReader(da) as src:
        #         img_xr = src.preview(nodata=0, dst_crs="epsg:3857")

        # with Reader(COGEO) as src:
        #     img_gdal = src.preview(nodata=0, dst_crs="epsg:3857")

        # assert img_xr.bounds == img_gdal.bounds
        # numpy.testing.assert_array_equal(img_xr.array, img_gdal.array)

        # Tile
        with rioxarray.open_rasterio(COGEO) as da:
            with XarrayReader(da) as src:
                img_xr = src.tile(1, 1, 1, nodata=0)

        with Reader(COGEO) as src:
            img_gdal = src.tile(1, 1, 1, nodata=0)

        assert img_xr.bounds == img_gdal.bounds
        numpy.testing.assert_array_equal(img_xr.array, img_gdal.array)

        # Part
        with rioxarray.open_rasterio(COGEO) as da:
            with XarrayReader(da) as src:
                bounds = list(src.tms.bounds(1, 1, 1))
                img_xr = src.part(bounds, nodata=0)

        with Reader(COGEO) as src:
            bounds = list(src.tms.bounds(1, 1, 1))
            img_gdal = src.part(bounds, nodata=0)

        assert [round(b, 6) for b in img_xr.bounds] == [
            round(b, 6) for b in img_gdal.bounds
        ]
        numpy.testing.assert_array_equal(img_xr.array, img_gdal.array)

        with rioxarray.open_rasterio(COGEO) as da:
            with XarrayReader(da) as src:
                bounds = list(src.tms.bounds(1, 1, 1))
                img_xr = src.part(
                    bounds, nodata=0, dst_crs="epsg:3857", width=20, height=20
                )

        with Reader(COGEO) as src:
            bounds = list(src.tms.bounds(1, 1, 1))
            img_gdal = src.part(
                bounds, nodata=0, dst_crs="epsg:3857", width=20, height=20
            )

        assert [round(b, 6) for b in img_xr.bounds] == [
            round(b, 6) for b in img_gdal.bounds
        ]
        numpy.testing.assert_array_equal(img_xr.array, img_gdal.array)


def test_xarray_partial_read():
    """test XarrayReader equality for part and tile methods."""
    arr = numpy.arange(0.0, 33 * 35 * 2, dtype="float32").reshape(2, 33, 35)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-170, 180, 10),
            "y": numpy.arange(-80, 85, 5),
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
        },
    )
    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})
    data.rio.write_crs("epsg:4326", inplace=True)
    with XarrayReader(data) as dst:
        # Tests for auto_expand
        # Test that a high-zoom tile will error with auto_expand=False
        tms = morecantile.tms.get("WebMercatorQuad")
        zoom = 10
        x, y = tms.xy(-170, -80)
        tile = tms._tile(x, y, zoom)
        bounds = tms.xy_bounds(tile)

        img = dst.tile(tile.x, tile.y, zoom, indexes=1)
        assert img.crs == "epsg:3857"
        assert img.bounds == bounds

        img_part = dst.part(
            bounds,
            bounds_crs="epsg:3857",
            dst_crs="epsg:3857",
            indexes=1,
            width=256,
            height=256,
        )
        assert img_part.crs == "epsg:3857"
        assert img_part.bounds == bounds
        numpy.testing.assert_array_equal(img.array, img_part.array)

        xmin, ymin, xmax, ymax = bounds
        geom = {
            "type": "Polygon",
            "coordinates": [
                [(xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax), (xmin, ymin)]
            ],
        }
        img_feature = dst.feature(
            geom,
            dst_crs="epsg:3857",
            shape_crs="epsg:3857",
            indexes=1,
            width=256,
            height=256,
        )
        assert img_feature.crs == "epsg:3857"
        assert img_feature.bounds == bounds
        numpy.testing.assert_array_equal(img.array, img_feature.array)


def test_titiler_multidi_issue102():
    """Better handle Inverted transform (SouthUp)"""
    # replicate zarr_store_v3.zarr from
    # https://github.com/developmentseed/titiler-multidim/tree/support-icechunk/tests/fixtures/zarr_store_v3.zarr
    arr = numpy.arange(0.0, 72 * 36 * 2, dtype="float32").reshape(2, 36, 72)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.linspace(-177.5, 177.5, 72),
            "y": numpy.linspace(-87.5, 87.5, 36),
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
        },
    )
    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})

    data.rio.write_crs("epsg:4326", inplace=True)
    with XarrayReader(data) as dst:
        assert dst.bounds == (-180.0, -90.0, 180.0, 90.0)
        # Check inverted transform
        # For NorthUp dataset it will be (5.0, -5.0)
        assert (dst.transform.a, dst.transform.e) == (5.0, 5.0)
        img = dst.preview(indexes=1)
        assert img.array.shape == (1, 36, 72)
        assert img.bounds == (-180.0, -90.0, 180.0, 90.0)

        with pytest.warns(
            UserWarning,
            match="Adjusting dataset latitudes to avoid re-projection overflow",
        ):
            img = dst.preview(indexes=1, dst_crs="epsg:3857")
        assert img.array.shape == (1, 56, 56)

        with pytest.warns(
            UserWarning,
            match="Adjusting dataset latitudes to avoid re-projection overflow",
        ):
            img = dst.tile(0, 0, 0)
        assert img.array.shape == (2, 256, 256)


@patch("rio_tiler.io.xarray.MAX_ARRAY_SIZE", 100000)
def test_max_pixels():
    """Should raise MaxPixelsError when trying to put too many pixels in memory."""
    arr = numpy.arange(0.0, 1000 * 500 * 3, dtype="float32").reshape(
        3, 500, 1000
    )  # 6000000 bytes
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.linspace(-177.5, 177.5, 1000),
            "y": numpy.linspace(87.5, -87.5, 500),
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2), datetime(2022, 1, 3)],
        },
    )
    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})

    data.rio.write_crs("epsg:4326", inplace=True)

    with XarrayReader(data) as dst:
        with pytest.raises(MaxArraySizeError):
            _ = dst.preview()

        with pytest.raises(MaxArraySizeError):
            _ = dst.tile(0, 0, 0)

        # Should not raise error when using a small area
        img = dst.tile(0, 0, 5)
        assert img.array.shape == (3, 256, 256)


def test_xarray_reader_nodata_option():
    """test XarrayReader."""
    # Create a 360/180 dataset that covers the whole world
    arr = numpy.arange(0.0, 360 * 180).reshape(1, 180, 360)
    arr[:, 0:50, 0:50] = 0  # we set the top-left corner to 0

    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-179.5, 180.5, 1),
            "y": numpy.arange(89.5, -90.5, -1),
            "time": [datetime(2022, 1, 1)],
        },
    )

    data.attrs.update({"valid_min": float(arr.min()), "valid_max": float(arr.max())})

    data.rio.write_crs("epsg:4326", inplace=True)
    assert data.rio.nodata is None
    with pytest.warns(
        UserWarning,
        match="Adjusting dataset latitudes to avoid re-projection overflow",
    ):
        with XarrayReader(data, options={"nodata": 0}) as dst:
            info = dst.info()
            assert info.height == 180
            assert info.width == 360
            assert info.count == 1

            img = dst.tile(0, 0, 1)
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 100, 100]  # pixel 100,100 shouldn't be masked
            assert dst.input.rio.nodata is None

            img = dst.part((-160, -80, 160, 80))
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 100, 100]  # pixel 100,100 shouldn't be masked

            # overwrite the nodata value to 0
            pt = dst.point(-179, 89)
            assert pt.array.shape[0] == 1
            assert not pt._mask[0]
            assert dst.input.rio.nodata is None

            feat = {
                "type": "Feature",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-180.0, 0],
                            [-180.0, 85.0511287798066],
                            [0, 85.0511287798066],
                            [0, 6.023673383202919e-13],
                            [-180.0, 0],
                        ]
                    ],
                },
                "properties": {"title": "XYZ tile (0, 0, 1)"},
            }

            img = dst.feature(feat)
            assert not img._mask.all()  # not all the mask value are set to 255
            assert img.array.mask[0, 0, 0]  # the top left pixel should be masked
            assert not img.array.mask[0, 50, 100]  # pixel 50,100 shouldn't be masked
            assert dst.input.rio.nodata is None


def test_xarray_reader_issue1091():
    """https://github.com/cogeotiff/rio-tiler/issues/1091"""
    # Multi band dataset
    data = numpy.zeros((3, 16, 16), dtype=numpy.uint8)
    data[0, 0:5, 0:5] = 255
    da = xarray.DataArray(
        data,
        dims=("band", "y", "x"),
        coords={
            "band": [1, 2, 3],
            "y": numpy.linspace(48.0, 40.0, 16),
            "x": numpy.linspace(-116.0, -108.0, 16),
        },
    ).rio.write_crs("EPSG:4326")

    with XarrayReader(input=da, options={}) as dst:
        info = dst.info()
        assert info.height == 16
        assert info.width == 16
        assert info.count == 3
        assert info.nodata_type == "None"
        assert info.dtype == "uint8"

        img = dst.preview()
        assert img.array.shape[0] == 3  # should have 3 bands
        assert img.nodata is None
        assert img.array[0, 0, 0] == 255
        assert img.array[0, -1, -1] == 0
        assert numpy.unique(img.array.mask) == numpy.array([False])

        # reproject the data in a second step
        imgr = img.reproject("EPSG:3857")

        # compare rioxarray reprojected array with our reprojected array
        img = dst.preview(dst_crs="EPSG:3857")
        numpy.testing.assert_array_equal(imgr.array.data, img.array.data)
        numpy.testing.assert_array_equal(imgr.array.mask[0], img.array.mask[0])

    # Single band dataset
    data = numpy.zeros((1, 16, 16), dtype=numpy.uint8)
    data[0, 0:5, 0:5] = 255
    da = xarray.DataArray(
        data,
        dims=("band", "y", "x"),
        coords={
            "band": [1],
            "y": numpy.linspace(48.0, 40.0, 16),
            "x": numpy.linspace(-116.0, -108.0, 16),
        },
    ).rio.write_crs("EPSG:4326")

    with XarrayReader(input=da, options={}) as dst:
        info = dst.info()
        assert info.height == 16
        assert info.width == 16
        assert info.count == 1
        assert info.nodata_type == "None"
        assert info.dtype == "uint8"

        img = dst.preview()
        assert img.array.shape[0] == 1  # should have 1 bands
        assert img.nodata is None
        assert img.array[0, 0, 0] == 255
        assert img.array[0, -1, -1] == 0
        assert numpy.unique(img.array.mask) == numpy.array([False])

        # reproject the data in a second step
        imgr = img.reproject("EPSG:3857")

        # compare rioxarray reprojected array with our reprojected array
        img = dst.preview(dst_crs="EPSG:3857")
        numpy.testing.assert_array_equal(imgr.array.data, img.array.data)
        numpy.testing.assert_array_equal(imgr.array.mask[0], img.array.mask[0])

    # Tile Method
    with XarrayReader(input=da, options={}) as dst:
        # Tile covering the top-left corner of the dataset
        img = dst.tile(5, 11, 5)
        assert img.nodata is None
        assert img.array.dtype == numpy.uint8

        # outside the dataset footprint
        assert img.array.mask[0, 0, 0]
        assert img.mask[0, 0] == 0

        # valid 255 pixel (not converted to 254)
        assert not img.array.mask[0, 50, 200]
        assert img.array[0, 50, 200] == 255
        assert img.mask[50, 200] == 255

        # valid 0 pixel
        assert not img.array.mask[0, -1, -1]
        assert img.array[0, -1, -1] == 0
