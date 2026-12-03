"""tests rio_tiler.io.xarray.XarrayReader"""

from datetime import datetime

import morecantile
import numpy
import pytest
import xarray
import zarr
from affine import Affine
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.transform import array_bounds, from_bounds
from rasterio.warp import reproject, transform_bounds
from xarray.backends.zarr import FillValueCoder

from rio_tiler.errors import PointOutsideBounds
from rio_tiler.experimental.xarray import GeoArrayReader
from rio_tiler.io import XarrayReader

from .conftest import requires_lt314
from .utils import coordinates_conventions


def test_geoxarray_reader():
    """test XarrayReader."""
    arr = numpy.arange(0.0, 3600 * 1800 * 2, dtype="float32").reshape(2, 1800, 3600)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
    )
    minv, maxv = float(arr.min()), float(arr.max())
    data.attrs.update({"valid_min": minv, "valid_max": maxv})

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        band_names=["2022-01-01T00:00:00.000000", "2022-01-02T00:00:00.000000"],
    ) as dst:
        assert dst.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]

        assert dst.crs == CRS.from_epsg(4326)
        assert dst.bounds == (-180.0, -90.0, 180.0, 90.0)
        assert dst.minzoom == dst.maxzoom == 0
        info = dst.info()
        assert info.band_metadata == [("b1", {}), ("b2", {})]
        assert info.band_descriptions == [
            ("b1", "2022-01-01T00:00:00.000000"),
            ("b2", "2022-01-02T00:00:00.000000"),
        ]
        assert info.height == 1800
        assert info.width == 3600
        assert info.count == 2
        assert info.attrs
        assert info.dimensions == ("time", "y", "x")
        assert info.minmax == [(minv, maxv), (minv, maxv)]

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        band_names=["2022-01-01T00:00:00.000000", "2022-01-02T00:00:00.000000"],
    ) as dst:
        info = dst.info()
        assert info.band_descriptions == [
            ("b1", "2022-01-01T00:00:00.000000"),
            ("b2", "2022-01-02T00:00:00.000000"),
        ]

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
        assert list(stats) == ["b2"]
        assert stats["b2"].description == "2022-01-02T00:00:00.000000"

        stats = dst.statistics(indexes=(1, 2))
        assert list(stats) == [
            "b1",
            "b2",
        ]

        with pytest.raises(IndexError, match="band index 0 out of range"):
            stats = dst.statistics(indexes=0)

        with pytest.raises(IndexError, match="band index 3 out of range"):
            stats = dst.statistics(indexes=(1, 3))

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

        tms = morecantile.tms.get("WebMercatorQuad")
        zoom = 10
        x, y = tms.xy(-170, -80)
        tile = tms._tile(x, y, zoom)
        bounds = tms.xy_bounds(tile)

        # Test that a high-zoom tile will succeed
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
        assert img.array.shape == (1, 1600, 3200)
        assert img.array.dtype == numpy.float32

        img = dst.part((-160, -80, 160, 80), dst_crs="epsg:3857", indexes=1)
        assert img.crs == "epsg:3857"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.array.shape == (1, 2352, 2696)

        img = dst.part(
            (-160, -80, 160, 80), dst_crs="epsg:3857", indexes=1, max_size=1024
        )
        assert img.crs == "epsg:3857"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.array.shape == (1, 894, 1024)

        img = dst.part((-160, -80, 160, 80), max_size=15, indexes=1)
        assert img.array.shape == (1, 8, 15)

        img = dst.part((-160, -80, 160, 80), width=40, height=35, indexes=1)
        assert img.array.shape == (1, 35, 40)

        img = dst.part(
            (-160, -80, 160, 80), max_size=15, resampling_method="bilinear", indexes=1
        )
        assert img.array.shape == (1, 8, 15)

        img = dst.preview()
        assert img.crs == "epsg:4326"
        assert img.array.shape[0] == 2
        assert img.array.dtype == numpy.float32
        assert img.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]
        assert img.array.shape == (2, 512, 1024)

        img = dst.preview(indexes=1)
        assert img.crs == "epsg:4326"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.array.shape == (1, 512, 1024)

        img = dst.preview(dst_crs="epsg:3857", indexes=2)
        assert img.crs == "epsg:3857"
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-02T00:00:00.000000"]
        assert img.array.shape == (1, 1024, 1024)

        img = dst.preview(max_size=None, indexes=1)
        assert img.array.shape == (1, 1800, 3600)

        img = dst.preview(dst_crs="epsg:3857", max_size=15, indexes=1)
        assert img.array.shape == (1, 15, 15)

        img = dst.preview(max_size=15, indexes=1)
        assert img.array.shape == (1, 8, 15)

        img = dst.preview(height=25, width=25, max_size=None, indexes=1)
        assert img.array.shape == (1, 25, 25)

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
        assert img.array.shape == (2, 1222, 3055)

        img = dst.feature(feat, indexes=2)
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-02T00:00:00.000000"]
        assert img.array.shape == (1, 1222, 3055)

        img = dst.feature(feat, dst_crs="epsg:3857", indexes=1)
        assert img.array.shape[0] == 1
        assert img.band_descriptions == ["2022-01-01T00:00:00.000000"]
        assert img.crs == "epsg:3857"
        assert img.array.shape == (1, 1601, 2875)

        img = dst.feature(feat, max_size=15, indexes=1)
        assert img.array.shape == (1, 6, 15)

        img = dst.feature(feat, width=50, height=45, indexes=1)
        assert img.array.shape == (1, 45, 50)


def test_geoxarray_reader_coordinates():
    """test XarrayReader."""
    # 3D array with time coordinates
    arr = numpy.arange(0.0, 3600 * 1800 * 2, dtype="float32").reshape(2, 1800, 3600)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
        },
    )

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
    ) as dst:
        assert dst.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]
        info = dst.info()
        assert info.band_descriptions == [
            ("b1", "2022-01-01T00:00:00.000000"),
            ("b2", "2022-01-02T00:00:00.000000"),
        ]

    # 2D array without coordinates
    arr = numpy.arange(0.0, 3600 * 1800, dtype="float32").reshape(1800, 3600)
    data = xarray.DataArray(arr, dims=("y", "x"))

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
    ) as dst:
        assert dst.band_descriptions == ["b1"]
        info = dst.info()
        assert info.band_descriptions == [
            ("b1", "b1"),
        ]

    # 2D array with name
    arr = numpy.arange(0.0, 3600 * 1800, dtype="float32").reshape(1800, 3600)
    data = xarray.DataArray(arr, dims=("y", "x"), name="data")

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
    ) as dst:
        assert dst.band_descriptions == ["data"]
        info = dst.info()
        assert info.band_descriptions == [
            ("b1", "data"),
        ]

    # 2D array without dims and coordinates
    arr = numpy.arange(0.0, 3600 * 1800, dtype="float32").reshape(1800, 3600)
    data = xarray.DataArray(arr)

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
    ) as dst:
        assert dst.band_descriptions == ["b1"]
        info = dst.info()
        assert info.band_descriptions == [
            ("b1", "b1"),
        ]


def test_geoxarray_reader_point():
    """test XarrayReader."""
    arr = numpy.arange(0.0, 3600 * 1800 * 2, dtype="float32").reshape(2, 1800, 3600)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-179.9, 180.1, 0.1),
            "y": numpy.arange(89.9, -90.1, -0.1),
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
        },
    )
    data.attrs.update({"valid_min": arr.min(), "valid_max": arr.max()})

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        band_names=["2022-01-01T00:00:00.000000", "2022-01-02T00:00:00.000000"],
    ) as dst:
        pt = dst.point(0, 0)
        assert pt.array.shape[0] == 2
        assert pt.band_descriptions == [
            "2022-01-01T00:00:00.000000",
            "2022-01-02T00:00:00.000000",
        ]
        assert pt.coordinates
        assert pt.pixel_location
        assert pt.array.dtype == numpy.float32

        xys = [[0, 2.499], [0, 2.501], [-4.999, 0], [-5.001, 0], [-170, 80]]
        for xy in xys:
            x = xy[0]
            y = xy[1]
            pt = dst.point(x, y)
            coords = pt.pixel_location
            numpy.testing.assert_array_equal(
                pt.data,
                data.values[:, coords[1], coords[0]],
            )

            # The GeoArray Reader assume coordinates registration to be `pixel` while
            # the xarray coordinates represent the center of the pixel.
            # So we need to shift the coordinates by half a pixel to get the correct value.
            transform = dst.transform
            x += transform.a / 2
            y += transform.e / 2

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
            transform = dst.transform
            x += transform.a / 2
            y += transform.e / 2
            assert pt.data[0] == data.sel(
                time="2022-01-01T00:00:00.000000", x=x, y=y, method="nearest"
            )


def test_geoxarray_reader_compat():
    """test XarrayReader."""
    arr = numpy.arange(0.0, 3600 * 1800 * 2, dtype="float32").reshape(2, 1800, 3600)
    data = xarray.DataArray(
        arr,
        dims=("time", "y", "x"),
        coords={
            "x": numpy.arange(-179.9, 180.1, 0.1),
            "y": numpy.arange(89.9, -90.1, -0.1),
            "time": [datetime(2022, 1, 1), datetime(2022, 1, 2)],
        },
    )
    data.attrs.update({"valid_min": arr.min(), "valid_max": arr.max()})
    data.rio.write_crs("epsg:4326", inplace=True)

    geo_dst = GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        band_names=["2022-01-01T00:00:00.000000", "2022-01-02T00:00:00.000000"],
    )

    dst = XarrayReader(data)
    assert dst.crs == geo_dst.crs

    assert dst.transform != geo_dst.transform

    # The bounds of the XarrayReader are calculated from the coordinates (node registration),
    # while the bounds of the GeoArrayReader are calculated from the transform.
    assert dst.bounds != geo_dst.bounds

    info = dst.info()
    geoinfo = geo_dst.info()
    assert info.band_descriptions == geoinfo.band_descriptions

    stats = dst.statistics()
    geostat = geo_dst.statistics()
    assert list(stats) == list(geostat)

    tms = morecantile.tms.get("WebMercatorQuad")
    zoom = 10
    x, y = tms.xy(-170, -80)
    tile = tms._tile(x, y, zoom)

    img = dst.tile(tile.x, tile.y, zoom, indexes=1)
    geoimg = geo_dst.tile(tile.x, tile.y, zoom, indexes=1)

    numpy.testing.assert_allclose(img.array, geoimg.array, rtol=0.001)


def test_geoxarray_nodata():
    """test nodata in xarray."""
    arr = numpy.arange(0.0, 3600 * 1800, dtype="float32").reshape(1800, 3600)
    arr[0:50, 0:50] = 0.0  # we set the top-left corner to 0

    data = xarray.DataArray(arr, dims=("y", "x"))
    data.attrs.update(
        {
            "valid_min": arr.min(),
            "valid_max": arr.max(),
            "_FillValue": 0.0,
        }
    )

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        options={},
    ) as dst:
        info = dst.info()
        assert info.nodata_type == "Nodata"

        img = dst.preview()
        assert numpy.ma.is_masked(img.array)
        assert img.array.mask[0, 0, 0]
        assert not img.array.mask[0, -1, -1]

    # missing_value
    data = xarray.DataArray(arr, dims=("y", "x"))
    data.attrs.update(
        {
            "valid_min": arr.min(),
            "valid_max": arr.max(),
            "missing_value": 0.0,
        }
    )
    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        options={},
    ) as dst:
        info = dst.info()
        assert info.nodata_type == "Nodata"

        img = dst.preview()
        assert numpy.ma.is_masked(img.array)
        assert img.array.mask[0, 0, 0]
        assert not img.array.mask[0, -1, -1]

    # fill_value (Xarray specific)
    data = xarray.DataArray(arr, dims=("y", "x"))
    data.attrs.update(
        {
            "valid_min": arr.min(),
            "valid_max": arr.max(),
            "fill_value": 0.0,
        }
    )
    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        options={},
    ) as dst:
        info = dst.info()
        assert info.nodata_type == "Nodata"

        img = dst.preview()
        assert numpy.ma.is_masked(img.array)
        assert img.array.mask[0, 0, 0]
        assert not img.array.mask[0, -1, -1]

    # nodata - GDAL like
    data = xarray.DataArray(arr, dims=("y", "x"))
    data.attrs.update(
        {
            "valid_min": arr.min(),
            "valid_max": arr.max(),
            "nodata": 0.0,
        }
    )

    with GeoArrayReader(
        input=data,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        options={},
    ) as dst:
        info = dst.info()
        assert info.nodata_type == "Nodata"

        img = dst.preview()
        assert numpy.ma.is_masked(img.array)
        assert img.array.mask[0, 0, 0]
        assert not img.array.mask[0, -1, -1]


@pytest.fixture
def zarr_dataset():
    """Create Zarr fixture."""
    store = zarr.storage.MemoryStore()
    dataset = zarr.create_group(store=store, zarr_format=3)
    zarrobj = dataset.create_array(
        "data",
        shape=(1800, 3600),
        chunks=(100, 100),
        dtype="float32",
        fill_value=-9999.0,
        dimension_names=("y", "x"),
        attributes={
            "_FillValue": FillValueCoder.encode(-9999.0, numpy.dtype("float32")),
        },
    )
    zarrobj[:] = numpy.arange(0.0, 3600 * 1800, dtype="float32").reshape(1800, 3600)
    zarrobj[0:50, 0:50] = -9999.0  # Add some nodata
    zarrobj[50:100, 0:50] = 0.0  # Add secondary nodata value
    zarr.consolidate_metadata(dataset.store)
    return store


@requires_lt314
def test_geoxarray_zarr_fill_value(zarr_dataset):
    """Interpret fill_value as Nodata within a Zarr Array."""
    ds = xarray.open_zarr(
        zarr_dataset,
        decode_times=False,
        decode_coords=False,
        consolidated=True,
        use_zarr_fill_value_as_mask=True,
        zarr_format=3,
    )

    xarray_array = ds["data"]
    geods = GeoArrayReader(
        input=xarray_array,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        options={},
    )
    # The FillValue is not a `nodata` value per say in Zarr V3 model
    assert geods._nodata_value is None
    img = geods.preview()
    assert numpy.ma.is_masked(img.array)
    assert img.array.mask[0, 0, 0]
    assert not img.array.mask[0, -1, -1]

    geods = GeoArrayReader(
        input=xarray_array,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        options={"nodata": 0.0},
    )
    # The FillValue is not a `nodata` value per say in Zarr V3 model
    assert geods._nodata_value is None
    # use max_size 3600 to return the full array without resampling
    img = geods.preview(max_size=3600)
    assert img.array.shape == (1, 1800, 3600)
    assert numpy.ma.is_masked(img.array)
    assert img.array.mask[0, 0, 0]
    assert img.array.mask[0, 50, 0]
    assert not img.array.mask[0, 100, 0]
    assert not img.array.mask[0, -1, -1]


def test_geoxarray_reader_coords():
    """Test GeoArrayReader with coordinates convention."""
    store = zarr.storage.MemoryStore()
    dataset = zarr.create_group(store=store, zarr_format=3)
    zarrobj = dataset.create_array(
        "data",
        shape=(1, 1800, 3600),
        chunks=(1, 100, 100),
        dtype="float32",
        dimension_names=("time", "y", "x"),
        attributes={
            "zarr_conventions": [
                coordinates_conventions,
            ],
            "coords:coordinates": {
                "time": {"type": "inline", "values": ["2024-01-01T00:00:00Z"]},
            },
        },
    )
    zarrobj[:] = numpy.arange(0.0, 3600 * 1800, dtype="float32").reshape(1, 1800, 3600)
    zarrobj[:, 0:50, 0:50] = -9999.0  # Add some nodata
    zarrobj[:, 50:100, 0:50] = 0.0  # Add secondary nodata value
    zarr.consolidate_metadata(dataset.store)

    ds = xarray.open_zarr(
        store,
        decode_times=False,
        decode_coords=False,
        consolidated=True,
        use_zarr_fill_value_as_mask=True,
        zarr_format=3,
    )

    xarray_array = ds["data"]
    geods = GeoArrayReader(
        input=xarray_array,
        crs=CRS.from_epsg(4326),
        transform=Affine.translation(-180, 90) @ Affine.scale(0.1, -0.1),
        options={},
    )
    assert geods.band_names == ["2024-01-01T00:00:00Z"]

    img = geods.preview()
    assert img.band_descriptions == ["2024-01-01T00:00:00Z"]


def _index_array() -> numpy.ndarray:
    """Array where each value gives its position: row * 1000 + column."""
    return (numpy.arange(200)[:, None] * 1000 + numpy.arange(300)[None, :]).astype(
        "float32"
    )


def _reference(transform, bbox, shape, dst_crs=CRS.from_epsg(4326)):
    """The array warped in one pass by rasterio, with the full Affine transform."""
    dst = numpy.full(shape, numpy.nan, dtype="float32")
    reproject(
        _index_array(),
        dst,
        src_transform=transform,
        src_crs=CRS.from_epsg(4326),
        dst_transform=from_bounds(*bbox, shape[1], shape[0]),
        dst_crs=dst_crs,
        resampling=Resampling.nearest,
        src_nodata=None,
        dst_nodata=numpy.nan,
    )
    return dst


def _assert_same(img, reference):
    """Same valid pixels and same values as the reference."""
    got = img.array[0].astype("float32").filled(numpy.nan)
    numpy.testing.assert_array_equal(numpy.isfinite(got), numpy.isfinite(reference))
    valid = numpy.isfinite(reference)
    assert valid.any()
    numpy.testing.assert_allclose(got[valid], reference[valid])


ROTATED_TRANSFORMS = {
    "rotation": Affine.translation(10.0, 41.0)
    @ Affine.rotation(30.0)
    @ Affine.scale(0.004, -0.004),
    # X follows the rows: rectilinear, but not axis-aligned
    "rotation-90": Affine(0.0, 0.004, 10.0, 0.004, 0.0, 40.0),
    "shear": Affine(0.004, 0.001, 10.0, 0.0005, -0.004, 41.0),
    # sensor grid of a polar orbit: rotation near 90 degrees, with shear
    "sensor-grid": Affine(3.6e-05, -0.00266, 10.9, -0.00242, -4.4e-05, 41.0),
}


@pytest.mark.parametrize(
    "transform", ROTATED_TRANSFORMS.values(), ids=ROTATED_TRANSFORMS.keys()
)
def test_geoxarray_rotated_transform(transform):
    """A transform with rotation or shear terms gives the same result as rasterio.warp."""
    crs = CRS.from_epsg(4326)
    data = xarray.DataArray(_index_array(), dims=("y", "x"))

    with GeoArrayReader(data, crs=crs, transform=transform) as src:
        # bounds: bounding box of the four corners of the array
        xs, ys = zip(
            *(
                (
                    transform.a * col + transform.b * row + transform.c,
                    transform.d * col + transform.e * row + transform.f,
                )
                for col, row in ((0, 0), (300, 0), (300, 200), (0, 200))
            ),
            strict=True,
        )
        assert src.bounds == pytest.approx((min(xs), min(ys), max(xs), max(ys)))
        w, s, e, n = src.bounds
        cx, cy, dx, dy = (w + e) / 2, (s + n) / 2, (e - w) / 4, (n - s) / 4

        # part: inside the array, and over its edge
        for bbox in ((cx - dx, cy - dy, cx + dx, cy + dy), (w - dx, s - dy, cx, cy)):
            img = src.part(bbox, bounds_crs=crs, width=64, height=64)
            assert img.crs == crs
            assert img.bounds == pytest.approx(bbox)
            _assert_same(img, _reference(transform, bbox, (64, 64)))

        # part: reprojection
        bbox = transform_bounds(
            crs, "EPSG:3857", cx - dx, cy - dy, cx + dx, cy + dy, densify_pts=21
        )
        img = src.part(bbox, bounds_crs="EPSG:3857", width=64, height=64)
        _assert_same(img, _reference(transform, bbox, (64, 64), CRS.from_epsg(3857)))

        # part: outside the array
        with pytest.raises(ValueError, match="do not intersect"):
            src.part((e + 1, n + 1, e + 2, n + 2), bounds_crs=crs)

        # tile
        tile = src.tms.tile(cx, cy, src.maxzoom)
        img = src.tile(tile.x, tile.y, tile.z)
        _assert_same(
            img,
            _reference(
                transform, src.tms.xy_bounds(tile), (256, 256), CRS.from_epsg(3857)
            ),
        )

        # preview: the array, with its own (rotated) transform
        img = src.preview(max_size=None)
        numpy.testing.assert_array_equal(img.array[0], _index_array())
        assert img.transform.almost_equals(transform)
        assert img.bounds == pytest.approx(src.bounds)

        # point: centre of the pixel (row 120, column 77)
        x = transform.a * 77.5 + transform.b * 120.5 + transform.c
        y = transform.d * 77.5 + transform.e * 120.5 + transform.f
        assert src.point(x, y, coord_crs=crs).array[0] == 120077

        # statistics and info don't depend on the transform
        assert src.statistics()["b1"].max == 199299
        assert src.info().bounds == pytest.approx(src.bounds)


def test_geoxarray_rotated_transform_point_outside():
    """A point in the bounds of a rotated array, but not in the array, is outside."""
    transform = ROTATED_TRANSFORMS["rotation"]
    data = xarray.DataArray(_index_array(), dims=("y", "x"))
    with GeoArrayReader(data, crs=CRS.from_epsg(4326), transform=transform) as src:
        w, s, e, n = src.bounds
        with pytest.raises(PointOutsideBounds):
            src.point(e - 1e-4, s + 1e-4, coord_crs=CRS.from_epsg(4326))


def test_geoxarray_rotated_transform_zoom():
    """The zoom levels of a rotated array are the ones of the same array not rotated."""
    crs = CRS.from_epsg(4326)
    data = xarray.DataArray(_index_array(), dims=("y", "x"))
    north_up = Affine(0.004, 0.0, 10.0, 0.0, -0.004, 41.0)
    with GeoArrayReader(data, crs=crs, transform=north_up) as src:
        expected = src.maxzoom

    for name in ("rotation", "rotation-90"):
        with GeoArrayReader(data, crs=crs, transform=ROTATED_TRANSFORMS[name]) as src:
            assert src.maxzoom == expected
            assert src.minzoom == expected


def test_geoxarray_rotated_transform_conventions():
    """The transform with rotation terms comes from the `spatial` zarr convention."""
    transform = ROTATED_TRANSFORMS["sensor-grid"]
    data = xarray.DataArray(_index_array(), dims=("y", "x"))
    data.attrs.update(
        {
            "zarr_conventions": [
                {"uuid": "689b58e2-cf7b-45e0-9fff-9cfc0883d6b4", "name": "spatial:"},
                {"uuid": "f17cb550-5864-4468-aeb7-f3180cfb622f", "name": "proj:"},
            ],
            "spatial:dimensions": ["y", "x"],
            "spatial:transform": list(transform)[:6],
            "proj:code": "EPSG:4326",
        }
    )
    with GeoArrayReader(data) as src:
        assert src.transform == transform
        w, s, e, n = src.bounds
        bbox = (w, s, (w + e) / 2, (s + n) / 2)
        img = src.part(bbox, bounds_crs=src.crs, width=32, height=32)
        _assert_same(img, _reference(transform, bbox, (32, 32)))


@pytest.mark.parametrize(
    "transform",
    [
        Affine(0.004, 0.0, 10.0, 0.0, -0.004, 41.0),  # north up
        Affine(0.004, 0.0, 10.0, 0.0, 0.004, 40.2),  # south up
    ],
    ids=["north-up", "south-up"],
)
def test_geoxarray_axis_aligned_transform(transform):
    """Axis-aligned transforms keep the usual code path."""
    data = xarray.DataArray(_index_array(), dims=("y", "x"))
    with GeoArrayReader(data, crs=CRS.from_epsg(4326), transform=transform) as src:
        assert src.transform == transform
        assert src.bounds == pytest.approx(array_bounds(200, 300, transform))
